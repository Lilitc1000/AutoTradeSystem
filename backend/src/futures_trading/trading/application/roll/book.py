"""换月事件与主连信号复权。

换月事件价格来自 **TQ 具体合约日线 open**（old/new 同交易日 open），
L7/L8 仅用于离线校验/补数据（`fetch_secondary_contract_map.py`、
`resolve_l7_underlying.py` 等），不参与生产事件价格生成。
理解校验数据时才需要 L7/L8 的关系：
- 换月前：L8=旧主力，L7=接下来的新主力；
- 换月后：L8=新主力，L7=刚退下来的旧主力。

这个关系只用于核对换月前后价格与价差；后复权用的 gap 直接取事件里的
old_price/new_price，与 L7/L8 文件来源无关。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from futures_trading.common.order_contract import Direction

from ....common.contract_key import is_month_contract as _is_month_contract
from ....common.errors import ValidationError
from ....common.market_data_dto import Bar
from ....common.trading_calendar import TradingCalendarError, trading_day_of
from ....common.types import Price
from ...infrastructure.market_data.contract_chain import MainContractMap
from ...infrastructure.market_data.parquet_store import DATA_ROOT

# B-6：裁决时效——最近裁决距今超过 3 个信号 bar 周期（按品种信号 bar 计数）
# 视同缺失，fail-closed 走 CLOSE_ONLY + P1 风险事件。计数口径天然容忍节假
# 日与夜盘/日盘会话间断（无 bar 就不推进），且随策略周期自适应。
ROLL_VERDICT_MAX_LAG = 3

# B-5：roll_adjust 唯一合法值集合与默认值。路由 Literal、BacktestJobSpec、
# 扫描、内置/CODE/IR 引擎、RollBook.adjust_bars 全部引用这里；新增值只改
# 本处（router 的 Pydantic Literal 因 mypy 不支持 unpack 需同步，测试守护）。
ROLL_ADJUST_MODES: tuple[str, ...] = ("difference", "ratio", "none")
DEFAULT_ROLL_ADJUST: Literal["ratio"] = "ratio"

# 换月事实表：validated 文件名承载离线重建的 canonical 事件，是唯一读取入口；
# 2026-12-27 起 canonical-tdx-history-20261227b：历史 2022-12-05..2025-12-31 以
# TDX 日线 + TQ 具体合约日线指纹推断（非 default40 已升级 585 条；106 条未解决保留
# legacy tq_daily）；2022-06-10..2022-12-02 仅保留 TDX L8/L9 预热日线及 daily-only
# 指纹换月（无 1m）；窗口前更早的混合日线与事件已删除。2026-12-10 起为 TQ
# main_contract_history（main_contract_schedule）。TQ mainmap 不得重写历史 TDX
# 换月；缺失也不回落 legacy TQ 原始事件。
# 回测/扫描/实盘复权/行情标记四处共用，禁止再各自拼文件名或现场造第二套事件。
ROLL_EVENTS_VALIDATED_FILENAME = "roll_events_validated.json"
# 仅 maintenance TQ staging/旧数据文件名；resolve_roll_events_path 不再返回它。
ROLL_EVENTS_FILENAME = "roll_events.json"


def validate_roll_adjust(value: object) -> str:
    """校验并返回 roll_adjust；非法值抛 ``ValidationError``（fail-closed）。"""
    text = str(value)
    if text not in ROLL_ADJUST_MODES:
        raise ValidationError(f"roll_adjust 必须是 {'/'.join(ROLL_ADJUST_MODES)}，收到 {text}")
    return text


def resolve_roll_events_path(data_root: str | Path | None = None) -> Path:
    """换月事件文件路径：只返回 canonical ``roll_events_validated.json``。

    canonical 由 ``scripts/data/rebuild_roll_events_canonical.py`` 离线维护
    （历史 TDX 推断保留到 2025-12-31，仅 2026-12-10 起 用 TQ mainmap；附
    ``roll_events_meta.json`` 版本/审计；maintenance 传 ``--preserve-before 2026-12-10``）。
    ``roll_events.json`` 仅为 maintenance TQ staging / legacy 旧输入；任何调用方
    都不得在 canonical 缺失时回落它（缺失由 ``RollBook.load`` 返回空书/
    ``source_present=False``，或由调用方 fail-closed）。
    只负责路径选择，不读取/校验内容；调用方用 ``RollBook.load`` 区分
    “文件缺失”（source_present=False）与“文件损坏”（ValidationError）。
    ``data_root`` 显式传入便于测试注入，缺省为生产 ``DATA_ROOT``。
    """
    root = Path(data_root) if data_root is not None else DATA_ROOT
    return root / ROLL_EVENTS_VALIDATED_FILENAME


@dataclass(frozen=True)
class RollEvent:
    symbol: str
    ts: datetime
    old_contract: str
    new_contract: str
    old_price: Decimal
    new_price: Decimal
    source: str = "l7_l8"
    verified: bool = False
    validation: str = ""
    mapping_override: str = ""

    @property
    def gap(self) -> Decimal:
        return self.new_price - self.old_price

    @classmethod
    def from_dict(cls, symbol: str, raw: dict[str, object]) -> RollEvent:
        try:
            return cls(
                symbol=symbol,
                ts=datetime.fromisoformat(str(raw["ts"])),
                old_contract=str(raw["old_contract"]),
                new_contract=str(raw["new_contract"]),
                old_price=Decimal(str(raw["old_price"])),
                new_price=Decimal(str(raw["new_price"])),
                source=str(raw.get("source", "l7_l8")),
                verified=bool(raw.get("verified", False)),
                validation=str(raw.get("validation", "")),
                mapping_override=str(raw.get("mapping_override", "")),
            )
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise ValidationError(f"换月事件格式错误 {symbol}: {exc}") from exc


@dataclass(frozen=True)
class RollVerdict:
    """最近一根已收信号 bar 的裁决快照（B-6，只读缓存，不重算不重放）。

    ``action``：HOLD（策略维持持仓，``direction`` 即持仓方向）/ FLAT
    （空仓或本根产出平仓结论）。``seq`` 是该品种「已收信号 bar」计数器
    在产生本裁决时的取值，换月执行根用它判定时效（超过
    ``ROLL_VERDICT_MAX_LAG`` 个信号 bar 周期视同缺失）。缓存只承载方向/
    动作结论，不含任何价格字段——与复权口径（B-1）零换算。
    """

    action: str  # HOLD / FLAT
    direction: Direction | None = None
    ts: datetime | None = None  # 产生该裁决的信号 bar 收盘时刻
    seq: int = 0


def normalize_contracts(bars_by_symbol: dict[str, list[Bar]]) -> dict[str, list[Bar]]:
    """回测内合约归一（设计 §3）：单品种单标签，禁止中途切真实合约。

    - 序列中任一 ``contract`` 不是合法月份合约（``rbl8``/``k9999``/``kq.m@``/
      空）→ 全序列统一为 ``{symbol}9999``（与 ``Instrument.contract`` 同源）；
    - 全为月份合约且只有一个值 → 保留（统一小写，避免大小写双标签）；
    - 全为月份合约但跨多个历史月份（真实换月）→ 统一为 ``{symbol}9999``，
      保持单标签且不丢 bar；
    - 同一 ``ts`` 出现多个月份合约 → ``ValidationError`` fail-closed（同品种
      同刻只允许一个合约，不跳过 bar，跳过会留指标缺口并掩盖数据错误）。
    """
    normalized: dict[str, list[Bar]] = {}
    for symbol, bars in bars_by_symbol.items():
        if not bars:
            normalized[symbol] = list(bars)
            continue
        contracts = {str(bar.contract or "") for bar in bars}
        months = {contract.lower() for contract in contracts if _is_month_contract(symbol, contract)}
        if any(not _is_month_contract(symbol, contract) for contract in contracts):
            label = f"{symbol}9999"
        elif len(months) == 1:
            label = next(iter(months))
        else:
            _reject_same_ts_contract_conflicts(symbol, bars)
            label = f"{symbol}9999"
        normalized[symbol] = [bar if str(bar.contract or "") == label else replace(bar, contract=label) for bar in bars]
    return normalized


def _reject_same_ts_contract_conflicts(symbol: str, bars: list[Bar]) -> None:
    """同一时间戳出现多个月份合约 → fail-closed（跨 ts 换月是正常序列）。"""
    by_ts: dict[object, set[str]] = {}
    for bar in bars:
        by_ts.setdefault(bar.ts, set()).add(str(bar.contract or "").lower())
    for ts, labels in by_ts.items():
        if len(labels) > 1:
            raise ValidationError(
                f"品种 {symbol} 回测同一时刻出现多个月份合约 {sorted(labels)} @ {ts}：同品种同刻只允许一个合约标签"
            )


class RollBook:
    """symbol → 按时间升序的换月事件。"""

    def __init__(self, events: dict[str, list[RollEvent]], *, source_present: bool = True) -> None:
        # 保留“有 key 但区间内 0 条”的品种，报告才能区分 NO_EVENT_DATA /
        # NO_EVENT_IN_RANGE（设计 §4 两种文案）。
        # source_present：事件文件是否存在。缺文件时报告须显式标记
        # NO_ROLL_DATA，不能伪装成“该品种无事件/不适用”（P1）。
        self.source_present = source_present
        self._known = set(events)
        self._events = {symbol: sorted(rows, key=lambda item: item.ts) for symbol, rows in events.items() if rows}
        # 精确匹配置信度高于大小写兜底：先建全量索引，冲突时保留首个。
        self._by_lower: dict[str, str] = {}
        for symbol in sorted(self._known):
            self._by_lower.setdefault(symbol.lower(), symbol)

    def _key_for(self, symbol: str) -> str | None:
        """先精确匹配，未命中再大小写不敏感兜底（81 品种中 29 个是大写 key）。"""
        if symbol in self._known:
            return symbol
        return self._by_lower.get(symbol.strip().lower())

    def has_symbol(self, symbol: str) -> bool:
        """事件文件是否包含该品种 key（含区间裁剪后 0 条的情况）。"""
        return self._key_for(symbol) is not None

    @classmethod
    def load(cls, path: str | Path) -> RollBook:
        file = Path(path)
        if not file.exists():
            return cls({}, source_present=False)
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"换月事件读取失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ValidationError("换月事件必须是 {symbol: [event...]}")
        events: dict[str, list[RollEvent]] = {}
        for symbol, rows in raw.items():
            if not isinstance(rows, list):
                continue
            events[str(symbol)] = [RollEvent.from_dict(str(symbol), row) for row in rows if isinstance(row, dict)]
        return cls(events)

    @classmethod
    def load_default(cls, data_root: str | Path | None = None) -> RollBook:
        """只加载 canonical 换月事实表（``roll_events_validated.json``）。

        文件缺失仍返回 ``source_present=False`` 的空 book（数据缺省），
        不回退 legacy TQ 原始事件；文件损坏抛 ``ValidationError``（调用方决定是否 fail-closed）。
        """
        return cls.load(resolve_roll_events_path(data_root))

    def events(self, symbol: str) -> list[RollEvent]:
        key = self._key_for(symbol)
        return list(self._events.get(key, [])) if key is not None else []

    def events_for(self, symbol: str) -> list[RollEvent]:
        """查询 symbol 的换月事件，并把 ``event.symbol`` 绑定为查询 symbol。

        事件文件 key 大小写不统一（81 个 key 中 29 个大写 RB/TA 等），而回测
        内部身份键使用**回测实际 symbol**（普通小写、CZCE 大写）。``events()``
        只做查询兜底，返回对象仍带文件原始 key；直接拿它做 pending/ownership
        索引会与 bar symbol 错配（CODE 误判 VERDICT_MISSING、IR 换月静默不执行）。
        本方法是唯一“事件 symbol 绑定查询 symbol”入口，CODE/IR/report 共用。
        """
        return [replace(event, symbol=symbol) for event in self.events(symbol)]

    def within(self, start: date | None, end: date | None) -> RollBook:
        """只保留所属**交易日**落在 [start, end] 的事件（含起止；None 不限）。

        裁剪口径 = trading_day_of(event.ts)（B-8 修正，2026-11-28）：事件 ts
        是换月交易日首根锚点（夜盘品种 = 前一自然日 21:00；无夜盘商品 09:00；
        金融 CFFEX 09:30），交易日归属换月日。旧实现按
        ts.date() 自然日裁剪，用户回测 start_date 恰为换月交易日时会把
        事件裁掉（区间漏平移、adj 缺 gap），end_date 恰为换月前一交易日时又
        会反向多含一条。start/end 为用户面日期，与回测 bar 区间同口径。

        回测限定日期区间时必须先裁剪：区间前的历史换月不应在区间首根 bar 被
        批量执行并触发 pause，也不应计入 roll_count 等报告统计。
        adjust_bars 只使用事件交易日晚于 bar 交易日的事件（Q5 交易日口径），
        区间前事件本就不会参与区间内 bar 的后复权，因此无需为复权保留区间前
        基准事件。

        日历不可用时 fail-closed 抛 ValidationError：现有调用方只有
        backtest_service._load_scoped_roll_book，回测引擎本身逐根 bar 都要
        trading_day_of，日历缺失时回测无论如何无法推进，故不提供放宽路径
        （与 _trading_day_fail_closed 同一取舍）。
        """
        if start is None and end is None:
            return self
        filtered = {
            symbol: [event for event in rows if self._trading_day_in_scope(event.ts, start, end)]
            for symbol, rows in self._events.items()
        }
        kept = RollBook(filtered, source_present=self.source_present)
        # 区间裁剪不能丢“品种有没有事件数据”这一信息。
        kept._known = set(self._known)
        kept._by_lower = dict(self._by_lower)
        return kept

    def _trading_day_in_scope(self, ts: datetime, start: date | None, end: date | None) -> bool:
        """事件 ts 所属交易日是否落在 [start, end]（fail-closed）。"""
        try:
            trading_day = trading_day_of(ts)
        except TradingCalendarError as exc:
            raise ValidationError(f"交易日历不可用，换月事件区间裁剪无法判定（fail-closed）：{exc}") from exc
        return (start is None or trading_day >= start) and (end is None or trading_day <= end)

    def symbols(self) -> list[str]:
        return sorted(self._events)

    def at(self, ts: datetime) -> list[RollEvent]:
        return [event for rows in self._events.values() for event in rows if event.ts == ts]

    def stats(self, symbols: list[str] | None = None) -> dict[str, int]:
        rows = [event for symbol in (symbols or self.symbols()) for event in self.events(symbol)]
        verified = sum(1 for event in rows if event.verified)
        return {
            "roll_count": len(rows),
            "roll_verified": verified,
            "roll_unverified": len(rows) - verified,
            # 生产事件来源是 TQ 具体合约日线；TDX/L7L8 只统计为历史遗留来源，
            # 不得把 tq_daily 误计入 roll_tdx。
            "roll_tq_daily": sum(1 for event in rows if event.source == "tq_daily"),
            "roll_tdx": sum(1 for event in rows if event.source in {"tdx", "l7_l8"}),
            "roll_tqsdk": sum(1 for event in rows if event.source == "tqsdk"),
            "roll_mapping_exceptions": sum(1 for event in rows if event.mapping_override),
        }

    def apply_contracts(self, bars: list[Bar], contract_map: MainContractMap) -> list[Bar]:
        """按合约映射给真实成交序列打上旧/新合约标签。"""
        return contract_map.apply_to_bars(bars)

    def _trading_day_fail_closed(self, moment: datetime) -> date:
        """复权边界用的交易日判定；日历不可用时 fail-closed（不静默退化）。

        与 engine day_first / common.trading_calendar 同源同口径（Q5）。
        """
        try:
            return trading_day_of(moment)
        except TradingCalendarError as exc:
            raise ValidationError(f"交易日历不可用，复权边界无法判定（fail-closed）：{exc}") from exc

    def adjust_bars(
        self,
        bars: list[Bar],
        *,
        mode: str = "ratio",
    ) -> list[Bar]:
        """对信号序列做后复权（最新段保持真实价格，INV-ADJ-2）。

        difference: 历史价格 += 后续所有换月 gap；
        ratio: 历史价格 *= 后续所有换月 new/old。

        平移边界（Q5，2026-11 修正）：**交易日比较**——
        ``trading_day_of(bar.ts) < trading_day_of(event.ts)`` 才平移。旧实现
        ``event.ts > bar.ts`` 是时钟比较（event.ts 为换月交易日首根：夜盘品种
        前一自然日 21:00、无夜盘商品 09:00、金融 CFFEX 09:30），会把
        夜盘品种换月交易日的夜盘段（21:00 起、已是新合约）错误 +gap，并在
        日盘首根制造 -gap 人工跳变 → ATR 尖峰。夜盘 bar 的交易日已归属次日，
        与事件交易日同日即不平移；换月根 adj 跳变 = 真实隔夜波动。产物打
        ``adj=True``（INV-ADJ-1：撮合/账本侧必须拒绝 adj bar）。
        """
        mode = validate_roll_adjust(mode)
        key = self._key_for(bars[0].symbol) if bars else None
        events = self._events.get(key, []) if key is not None else []
        if not events or mode == "none":
            return list(bars)
        # 事件交易日只与事件相关，逐事件算一次；bar 逐根判定（Q5）。
        timelines = [(self._trading_day_fail_closed(event.ts), event) for event in events]
        adjusted: list[Bar] = []
        for bar in bars:
            bar_td = self._trading_day_fail_closed(bar.ts)
            later = [event for event_td, event in timelines if event_td > bar_td]
            if not later:
                adjusted.append(bar)
                continue
            if mode == "difference":
                offset = sum((event.gap for event in later), Decimal("0"))
                if offset == 0:
                    adjusted.append(bar)
                    continue
                adjusted.append(
                    replace(
                        bar,
                        open=Price(Decimal(bar.open) + offset),
                        high=Price(Decimal(bar.high) + offset),
                        low=Price(Decimal(bar.low) + offset),
                        close=Price(Decimal(bar.close) + offset),
                        adj=True,
                    )
                )
            else:
                factor = Decimal("1")
                for event in later:
                    if event.old_price != 0:
                        factor *= event.new_price / event.old_price
                if factor == 1:
                    adjusted.append(bar)
                    continue
                adjusted.append(
                    replace(
                        bar,
                        open=Price(Decimal(bar.open) * factor),
                        high=Price(Decimal(bar.high) * factor),
                        low=Price(Decimal(bar.low) * factor),
                        close=Price(Decimal(bar.close) * factor),
                        adj=True,
                        adj_factor=factor,
                    )
                )
        return adjusted


__all__ = [
    "DEFAULT_ROLL_ADJUST",
    "ROLL_ADJUST_MODES",
    "ROLL_EVENTS_FILENAME",
    "ROLL_EVENTS_VALIDATED_FILENAME",
    "RollBook",
    "RollEvent",
    "normalize_contracts",
    "resolve_roll_events_path",
    "validate_roll_adjust",
]
