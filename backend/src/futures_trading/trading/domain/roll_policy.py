"""换月领域契约：``RollPolicy`` 纯决策，不依赖 DB/网络/时钟。

边界：
- 只做纯计算：输入快照 → 输出移仓计划；不写库、不发单、不改持仓。
- 实盘 16:30 判定与回测 adapter 必须共用本模块（INV-ROLL-18），
  执行时点统一为事件后第一个可交易执行 bar 的 ``open``（INV-ROLL-22）。

关键不变量（设计 §3 / §18 用户已确认口径）：
- INV-ROLL-3/4：先平旧后开新；``close_qty == planned_qty``；
  ``open_qty == min(planned_qty, position_cap_remaining)``，超限差额只缩新仓
  并记 ``ROLL_REDUCED_BY_POSITION_LIMIT``，不得留在旧合约。
- INV-ROLL-5/7：策略仓与手工仓分开成组；手工仓/系统外仓不创建 ownership。
  系统外仓有柜台均价才纳入；均价缺失只标 ``COST_UNKNOWN``，该部分不平不迁。
- INV-ROLL-8/9：保护单按价差迁移，
  ``new_trigger = new_fill_avg + (old_trigger - old_cost_basis)``，多空同公式；
  tick 对齐与交易所价格范围由调用方传入的校验器裁决，不合法转人工。
- INV-ROLL-21：16:30 只生成计划（``WAITING_EXEC_BAR``），不在收盘后下单。

时间口径：本模块不读取 ``datetime.now()``；时间列由调用方落库（容器 TZ=Asia/Shanghai）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from ...common.errors import ValidationError
from ...common.types import ZERO, Price, Quantity, round_to_tick
from .model.signal import Direction

# 计划初始/阻断状态（完整状态机见设计 §6.2，此处只产出初始状态）
ROLL_STATUS_WAITING_EXEC_BAR = "WAITING_EXEC_BAR"
ROLL_STATUS_MANUAL_REQUIRED = "MANUAL_REQUIRED"

# trigger_source（设计 §6.1）
ROLL_TRIGGER_VALIDATED_EVENT = "validated_event"
ROLL_TRIGGER_LIVE_PREOPEN = "live_preopen"
ROLL_TRIGGER_MANUAL = "manual"
ROLL_TRIGGER_BACKTEST = "backtest"

# 腿分组 / 类型（设计 §6.1）
ROLL_LEG_GROUP_STRATEGY = "STRATEGY"
ROLL_LEG_GROUP_MANUAL = "MANUAL"
ROLL_LEG_TYPE_CLOSE_OLD = "CLOSE_OLD"
ROLL_LEG_TYPE_OPEN_NEW = "OPEN_NEW"
ROLL_LEG_TYPE_PROTECTIVE_CANCEL = "PROTECTIVE_CANCEL"
ROLL_LEG_TYPE_PROTECTIVE_REBUILD = "PROTECTIVE_REBUILD"

# 平旧桶 offset：SHFE 类必须拆今昨（设计 §2「平旧腿」）
ROLL_OFFSET_CLOSE_TODAY = "CLOSE_TODAY"
ROLL_OFFSET_CLOSE_YESTERDAY = "CLOSE_YESTERDAY"
ROLL_OFFSET_CLOSE = "CLOSE"

# 阻断/事件原因码（写状态机与 risk_events 时使用，禁止只打日志）
REASON_COST_UNKNOWN = "COST_UNKNOWN"
REASON_REDUCED_BY_POSITION_LIMIT = "ROLL_REDUCED_BY_POSITION_LIMIT"
REASON_QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
REASON_OWNERSHIP_INCONSISTENT = "OWNERSHIP_INCONSISTENT"
REASON_BUCKET_MISMATCH = "BUCKET_MISMATCH"
REASON_NO_ROLLABLE_QTY = "NO_ROLLABLE_QTY"
REASON_PROTECTIVE_ACTIVE = "PROTECTIVE_ACTIVE"
REASON_PROTECTIVE_QTY_EXCEEDS_OWNERSHIP = "PROTECTIVE_QTY_EXCEEDS_OWNERSHIP"
REASON_PROTECTIVE_DIRECTION_MISMATCH = "PROTECTIVE_DIRECTION_MISMATCH"
REASON_PROTECTIVE_PRICE_INVALID = "PROTECTIVE_PRICE_INVALID"

PriceValidator = Callable[[Decimal], bool]


@dataclass(frozen=True)
class ProtectiveSpec:
    """活动保护单快照（来自 ``protective_orders``，只读）。

    ``instance_id is None`` 视为手工仓保护单；非空视为策略仓保护单
    （与设计 §8「instance_id 与归属一致」同口径）。
    """

    protective_id: str
    kind: str  # STOP_LOSS / TAKE_PROFIT
    trigger_price: Decimal
    trigger_when: str  # LTE / GTE
    quantity: Quantity
    position_direction: Direction
    instance_id: str | None = None
    oco_group: str | None = None
    status: str = "ARMED"

    @property
    def leg_group(self) -> str:
        return ROLL_LEG_GROUP_MANUAL if self.instance_id is None else ROLL_LEG_GROUP_STRATEGY


@dataclass(frozen=True)
class CloseLegPlan:
    """平旧腿：SHFE 按今昨桶拆分，非 SHFE 合并为 CLOSE。"""

    offset: str
    quantity: Quantity


@dataclass(frozen=True)
class OpenLegPlan:
    """开新腿：按归属组拆分；总量已受策略上限约束。"""

    leg_group: str
    quantity: Quantity


@dataclass(frozen=True)
class MigratedTrigger:
    """价差迁移后的触发价校验结果（``reason`` 非空即不可迁移）。"""

    price: Price | None
    reason: str | None = None


@dataclass(frozen=True)
class ProtectiveMigrationPlan:
    """保护单价差迁移计划：新仓成交均价未出前只保存价差。

    ``cost_basis_source`` 与 ``cost_basis_price`` 逐条记录旧仓基准价来源
    （设计 §6.1 ``roll_legs.cost_basis_source``）：策略组 ``OWNERSHIP``、
    系统外仓 ``BROKER_AVG``、纯手工仓 ``TRADES``。
    """

    protective_id: str
    leg_group: str
    kind: str
    trigger_when: str
    position_direction: Direction
    quantity: Quantity
    old_trigger_price: Price
    cost_basis_price: Price
    oco_group: str | None = None
    cost_basis_source: str | None = None

    @property
    def price_delta(self) -> Decimal:
        """价差 = 旧触发价 − 旧仓开仓基准价；多空同一公式，符号自带方向。"""
        return Decimal(self.old_trigger_price) - Decimal(self.cost_basis_price)

    def resolve(
        self,
        new_fill_avg: Decimal,
        *,
        tick_size: Decimal,
        price_validator: PriceValidator | None = None,
    ) -> MigratedTrigger:
        """按新仓成交均价计算新触发价并做 tick/价格边界校验。"""
        return migrate_trigger_price(
            old_trigger_price=self.old_trigger_price,
            old_cost_basis_price=self.cost_basis_price,
            new_fill_avg=new_fill_avg,
            kind=self.kind,
            position_direction=self.position_direction,
            tick_size=tick_size,
            price_validator=price_validator,
        )


@dataclass(frozen=True)
class RollInput:
    """换月决策输入快照（同一账号、同一 symbol、旧合约）。

    数量口径见设计 §5：``net_qty`` 是柜台净持仓（权威），
    ``strategy_qty`` 来自活动 ownership，``manual_qty`` 是本地可追溯手工仓，
    ``external_qty`` 是 ``manual_qty`` 中无本地成交投影的系统外仓部分。
    """

    symbol: str
    old_contract: str
    new_contract: str
    direction: Direction
    net_qty: Quantity
    strategy_qty: Quantity
    manual_qty: Quantity
    today_qty: Quantity
    yesterday_qty: Quantity
    external_qty: Quantity = Quantity(ZERO)
    position_cap_remaining: Quantity | None = None
    protectives: tuple[ProtectiveSpec, ...] = ()
    cost_basis_price: Decimal | None = None
    # 旧仓基准价来源：BROKER_AVG（柜台均价）/ TRADES（本地成交加权）/
    # OWNERSHIP（显式传入的归属基准）。缺省 None 时策略组按 OWNERSHIP 处理。
    cost_basis_source: str | None = None
    broker_avg_price: Decimal | None = None
    quote_ready: bool = True
    # 是否 SHFE 类（区分平今/平昨）。``None`` = 交易所元数据缺失，按 fail-closed
    # 视为 SHFE 类：宁可多拆今昨，也不得对 SHFE 今仓发通用 CLOSE 被柜台拒单。
    shfe_like: bool | None = None

    @property
    def is_shfe_like(self) -> bool:
        """缺失交易所信息时 fail-closed 返回 True（见字段注释）。"""
        return True if self.shfe_like is None else self.shfe_like

    def __post_init__(self) -> None:
        for name in ("symbol", "old_contract", "new_contract"):
            if not str(getattr(self, name)).strip():
                raise ValidationError(f"{name} 不能为空")
        if self.old_contract == self.new_contract:
            raise ValidationError("old_contract 与 new_contract 不能相同")
        for name in (
            "net_qty",
            "strategy_qty",
            "manual_qty",
            "today_qty",
            "yesterday_qty",
            "external_qty",
        ):
            if Decimal(getattr(self, name)) < ZERO:
                raise ValidationError(f"{name} 不能为负")
        if Decimal(self.external_qty) > Decimal(self.manual_qty):
            raise ValidationError("external_qty 不能大于 manual_qty")
        if self.position_cap_remaining is not None and Decimal(self.position_cap_remaining) < ZERO:
            raise ValidationError("position_cap_remaining 不能为负")


@dataclass(frozen=True)
class RollDecision:
    """移仓决策输出（可直接落 ``roll_plans`` / ``roll_legs``）。

    ``manual_required`` 表示硬阻断（不可自动执行）；
    ``manual_followup`` 表示可执行已知部分，但剩余需人工（``COST_UNKNOWN``）。
    """

    planned_qty: Quantity
    close_qty: Quantity
    open_qty: Quantity
    reduced_qty: Quantity
    cost_unknown_qty: Quantity
    strategy_qty: Quantity
    manual_qty: Quantity
    external_qty: Quantity
    close_legs: tuple[CloseLegPlan, ...] = ()
    open_legs: tuple[OpenLegPlan, ...] = ()
    protective_plans: tuple[ProtectiveMigrationPlan, ...] = ()
    protective_cancel_ids: tuple[str, ...] = ()
    blocked_reasons: tuple[str, ...] = ()
    initial_status: str = ROLL_STATUS_WAITING_EXEC_BAR
    executable: bool = True
    deferred: bool = False
    manual_required: bool = False
    manual_followup: bool = False
    cost_basis_source: str | None = None
    cost_basis_price: Price | None = None


def migrate_trigger_price(
    *,
    old_trigger_price: Decimal,
    old_cost_basis_price: Decimal,
    new_fill_avg: Decimal,
    kind: str,
    position_direction: Direction,
    tick_size: Decimal,
    price_validator: PriceValidator | None = None,
) -> MigratedTrigger:
    """价差迁移：``new = new_fill_avg + (old_trigger - old_cost_basis)``。

    多空同一公式；方向由价差符号与 ``kind`` 的合法区间共同校验。
    - tick 对齐后再校验，不对价格做额外放宽/收紧（INV-ROLL-9）。
    - 多头止损必须低于新均价、多头止盈必须高于新均价；空头相反。
    """
    if Decimal(tick_size) <= ZERO:
        raise ValidationError("tick_size 必须为正")
    raw = Decimal(new_fill_avg) + (Decimal(old_trigger_price) - Decimal(old_cost_basis_price))
    if raw <= ZERO:
        return MigratedTrigger(price=None, reason=REASON_PROTECTIVE_PRICE_INVALID)
    price = round_to_tick(raw, Decimal(tick_size))
    if price <= ZERO:
        return MigratedTrigger(price=None, reason=REASON_PROTECTIVE_PRICE_INVALID)

    fill = Decimal(new_fill_avg)
    is_long = position_direction is Direction.LONG
    if kind == "STOP_LOSS":
        valid_side = price < fill if is_long else price > fill
    elif kind == "TAKE_PROFIT":
        valid_side = price > fill if is_long else price < fill
    else:
        valid_side = True
    if not valid_side:
        return MigratedTrigger(price=None, reason=REASON_PROTECTIVE_PRICE_INVALID)
    if price_validator is not None and not price_validator(price):
        return MigratedTrigger(price=None, reason=REASON_PROTECTIVE_PRICE_INVALID)
    return MigratedTrigger(price=Price(price))


def _split_close_buckets(
    planned: Decimal,
    today: Decimal,
    yesterday: Decimal,
    *,
    shfe_like: bool,
) -> tuple[CloseLegPlan, ...] | None:
    """平旧桶拆分：SHFE 类按今昨桶拆；非 SHFE 合并为单条 ``CLOSE``。

    SHFE 类（SHFE/INE）柜台要求平今/平昨分别报单；DCE/CZCE/CFFEX/GFEX 只有
    通用平仓，若发 ``CLOSE_TODAY`` 会被映射为 SHFE 专用 offset='3' 拒单
    （设计 §2；与 ``application/projections.split_close_plans`` 同口径）。

    迁移量可能小于柜台净持仓（``COST_UNKNOWN`` 部分保留旧合约），
    剩余桶选择属于实现裁决；本函数固定"先平昨"（与策略/人工平仓一致）。
    """
    if planned < ZERO:
        return None
    if planned == ZERO:
        return ()
    if planned > today + yesterday:
        return None
    if not shfe_like:
        return (CloseLegPlan(ROLL_OFFSET_CLOSE, Quantity(planned)),)
    close_yesterday = min(yesterday, planned)
    close_today = planned - close_yesterday
    legs: list[CloseLegPlan] = []
    if close_yesterday > ZERO:
        legs.append(CloseLegPlan(ROLL_OFFSET_CLOSE_YESTERDAY, Quantity(close_yesterday)))
    if close_today > ZERO:
        legs.append(CloseLegPlan(ROLL_OFFSET_CLOSE_TODAY, Quantity(close_today)))
    return tuple(legs)


@dataclass(frozen=True)
class RollPolicy:
    """换月决策策略（无状态）；配置项只影响重试口径，不改变数量/方向规则。"""

    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.max_attempts <= 0:
            raise ValidationError("max_attempts 必须为正")

    def decide(self, inp: RollInput) -> RollDecision:
        """生成移仓计划；所有阻断都显式返回，不做静默跳过（INV-ROLL-20）。"""
        reasons: list[str] = []

        def block(reason: str) -> None:
            if reason not in reasons:
                reasons.append(reason)

        net = Decimal(inp.net_qty)
        strategy = Decimal(inp.strategy_qty)
        manual = Decimal(inp.manual_qty)
        external = Decimal(inp.external_qty)
        today = Decimal(inp.today_qty)
        yesterday = Decimal(inp.yesterday_qty)

        hard_blocked = False
        deferred = False

        # 归属勾稽：负数已在输入校验拦截，这里只校验不超过柜台净持仓。
        if strategy + manual > net:
            block(REASON_OWNERSHIP_INCONSISTENT)
            hard_blocked = True
        if today + yesterday != net:
            block(REASON_BUCKET_MISMATCH)
            hard_blocked = True

        # 系统外仓无柜台均价：该部分不平不迁，计划其余部分仍可执行。
        cost_unknown = external if inp.broker_avg_price is None else ZERO
        if cost_unknown > ZERO:
            block(REASON_COST_UNKNOWN)

        planned = strategy + manual - cost_unknown
        if planned <= ZERO:
            block(REASON_NO_ROLLABLE_QTY)
            hard_blocked = True
        # 勾稽：可迁移量 + 不可迁移（均价缺失）量必须精确等于柜台净持仓；
        # 差额若既非手工仓也未识别为系统外仓，说明归属数据不一致，必须转人工。
        if planned + cost_unknown != net:
            block(REASON_OWNERSHIP_INCONSISTENT)
            hard_blocked = True

        close_legs: tuple[CloseLegPlan, ...] = ()
        if planned > ZERO:
            split = _split_close_buckets(planned, today, yesterday, shfe_like=inp.is_shfe_like)
            if split is None:
                block(REASON_BUCKET_MISMATCH)
                hard_blocked = True
            else:
                close_legs = split

        # INV-ROLL-4/23：旧仓全平；新仓受策略单品种上限约束，差额只缩新仓。
        cap = planned if inp.position_cap_remaining is None else min(planned, Decimal(inp.position_cap_remaining))
        open_qty: Decimal = cap if not hard_blocked else ZERO
        reduced: Decimal = planned - open_qty if not hard_blocked else ZERO
        if reduced > ZERO:
            block(REASON_REDUCED_BY_POSITION_LIMIT)

        open_legs: list[OpenLegPlan] = []
        group_open: dict[str, Decimal] = {ROLL_LEG_GROUP_STRATEGY: ZERO, ROLL_LEG_GROUP_MANUAL: ZERO}
        if open_qty > ZERO:
            # 缩量分配：策略组优先，剩余给手工/系统外组（实现裁决，总量不超限）。
            strategy_open = min(strategy, open_qty)
            manual_open = open_qty - strategy_open
            group_open[ROLL_LEG_GROUP_STRATEGY] = strategy_open
            group_open[ROLL_LEG_GROUP_MANUAL] = manual_open
            if strategy_open > ZERO:
                open_legs.append(OpenLegPlan(ROLL_LEG_GROUP_STRATEGY, Quantity(strategy_open)))
            if manual_open > ZERO:
                open_legs.append(OpenLegPlan(ROLL_LEG_GROUP_MANUAL, Quantity(manual_open)))

        protective_plans: list[ProtectiveMigrationPlan] = []
        cancel_ids: list[str] = []

        def group_cost_basis(group: str) -> tuple[Decimal | None, str | None]:
            """按归属取旧仓基准价（设计 §5/§8）：策略仓 OWNERSHIP、系统外仓 BROKER_AVG、
            纯手工仓 TRADES；缺失即返回 None，由调用点转 ``COST_UNKNOWN``。"""
            if group == ROLL_LEG_GROUP_STRATEGY:
                if inp.cost_basis_price is None:
                    return None, None
                return inp.cost_basis_price, (inp.cost_basis_source or "OWNERSHIP")
            if external > ZERO:
                if inp.broker_avg_price is None:
                    return None, None
                return inp.broker_avg_price, "BROKER_AVG"
            if inp.cost_basis_price is None:
                return None, None
            # 纯手工组沿用调用方声明的基准来源（柜台均价/本地成交），
            # 不得硬编码 TRADES 与计划级 cost_basis_source 矛盾。
            return inp.cost_basis_price, (inp.cost_basis_source or "TRADES")

        for spec in inp.protectives:
            cancel_ids.append(spec.protective_id)
            group = spec.leg_group
            if spec.position_direction != inp.direction:
                block(REASON_PROTECTIVE_DIRECTION_MISMATCH)
                hard_blocked = True
                continue
            if spec.status != "ARMED":
                # 保护单已触发/执行中：本轮不移仓，等终态后下一轮重新评估。
                block(REASON_PROTECTIVE_ACTIVE)
                deferred = True
                continue
            owner_qty = strategy if group == ROLL_LEG_GROUP_STRATEGY else manual - cost_unknown
            if Decimal(spec.quantity) > owner_qty:
                block(REASON_PROTECTIVE_QTY_EXCEEDS_OWNERSHIP)
                hard_blocked = True
                continue
            basis_price, basis_source = group_cost_basis(group)
            if basis_price is None:
                block(REASON_COST_UNKNOWN)
                hard_blocked = True
                continue
            rebuild_qty = min(Decimal(spec.quantity), group_open.get(group, ZERO))
            if rebuild_qty <= ZERO:
                # 该组缩量到 0：旧单随旧仓撤销，但不重建保护单。
                continue
            protective_plans.append(
                ProtectiveMigrationPlan(
                    protective_id=spec.protective_id,
                    leg_group=group,
                    kind=spec.kind,
                    trigger_when=spec.trigger_when,
                    position_direction=spec.position_direction,
                    quantity=Quantity(rebuild_qty),
                    old_trigger_price=Price(Decimal(spec.trigger_price)),
                    cost_basis_price=Price(Decimal(basis_price)),
                    oco_group=spec.oco_group,
                    cost_basis_source=basis_source,
                )
            )

        if not inp.quote_ready:
            # 16:30 收盘后行情必然 closed；仅表示"等执行 bar"，不是人工阻断。
            block(REASON_QUOTE_UNAVAILABLE)
            deferred = True

        if hard_blocked:
            # 硬阻断：不得携带任何可执行腿/缩量残留，避免执行器误用半成品计划；
            # 也不得撤旧保护单——旧仓仍在，撤保护等于裸仓（MANUAL_REQUIRED 由人工处置）。
            close_legs = ()
            open_legs = []
            group_open = {ROLL_LEG_GROUP_STRATEGY: ZERO, ROLL_LEG_GROUP_MANUAL: ZERO}
            protective_plans = []
            cancel_ids = []
            open_qty = ZERO
            reduced = ZERO
            if REASON_REDUCED_BY_POSITION_LIMIT in reasons:
                reasons.remove(REASON_REDUCED_BY_POSITION_LIMIT)

        executable = not hard_blocked and not deferred
        initial_status = ROLL_STATUS_MANUAL_REQUIRED if hard_blocked else ROLL_STATUS_WAITING_EXEC_BAR
        # 计划级来源仅作展示参考，``roll_legs.cost_basis_source`` 才是逐腿真相。
        cost_basis_source: str | None = None
        if inp.cost_basis_price is not None:
            cost_basis_source = inp.cost_basis_source
            if cost_basis_source is None:
                if external > ZERO and inp.broker_avg_price is not None:
                    cost_basis_source = "BROKER_AVG"
                elif strategy > ZERO:
                    cost_basis_source = "OWNERSHIP"
                elif manual > ZERO:
                    cost_basis_source = "TRADES"

        return RollDecision(
            planned_qty=Quantity(planned),
            close_qty=Quantity(sum((Decimal(leg.quantity) for leg in close_legs), Decimal("0"))),
            open_qty=Quantity(Decimal(open_qty)),
            reduced_qty=Quantity(reduced),
            cost_unknown_qty=Quantity(cost_unknown),
            strategy_qty=Quantity(strategy),
            manual_qty=Quantity(manual),
            external_qty=Quantity(external),
            close_legs=close_legs,
            open_legs=tuple(open_legs),
            protective_plans=tuple(protective_plans),
            protective_cancel_ids=tuple(cancel_ids),
            blocked_reasons=tuple(reasons),
            initial_status=initial_status,
            executable=executable,
            deferred=deferred,
            manual_required=hard_blocked,
            manual_followup=cost_unknown > ZERO,
            cost_basis_source=cost_basis_source,
            cost_basis_price=(Price(Decimal(inp.cost_basis_price)) if inp.cost_basis_price is not None else None),
        )
