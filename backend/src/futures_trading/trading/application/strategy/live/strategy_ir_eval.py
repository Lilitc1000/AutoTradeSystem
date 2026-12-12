"""``IrRuntime`` 的条件求值 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出三值逻辑求值体：AND/OR/NOT/CMP 真值表、
跨周期 as-of 取 bar/指标、DATA_GAP 判定与无未来函数记录逐字保留
（INV-RT-02/03/05）。mixin 不定义 ``__init__``/``super()``；
依赖属性与跨 mixin 方法在 ``_IrEvalBase`` 类级声明。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from futures_trading.common.order_contract import Direction

from .....common.market_data_dto import Bar
from .....common.types import ZERO
from ....domain.strategy_contract import as_decimal, timeframe_minutes
from .strategy_ir_helpers import MAX_LOOKAHEAD_VIOLATIONS, STALE_GAP_MULTIPLIER, _as_int, _compare
from .strategy_ir_types import (
    FALSE,
    TRUE,
    UNKNOWN,
    ConditionResult,
    IrOwnership,
    LookaheadViolation,
    _IndicatorSeries,
    _Position,
)


class _IrEvalBase:
    _series: dict[tuple[str, str, str], _IndicatorSeries]
    _closed: dict[tuple[str, str], list[Bar]]
    _closed_ts: dict[tuple[str, str], list[datetime]]
    _last_prices: dict[str, Decimal]
    _ownership: dict[str, IrOwnership]
    _positions: dict[str, _Position]
    _top_params: dict[str, object]
    _params_schema: dict[str, dict[str, object]]
    _lookahead_checks: int
    _lookahead_violations: list[dict[str, object]]
    _lookahead_enabled: bool
    _series_key: Callable[..., tuple[str, str, str]]


class IrEvalMixin(_IrEvalBase):
    def evaluate_condition(
        self,
        node: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        *,
        rule_params: Mapping[str, object] | None = None,
    ) -> ConditionResult:
        """公开的三值条件求值（单测真值表直接复用）。"""
        value, used, gap = self._eval_node(node, symbol, event_ts, rule_params or {})
        return ConditionResult(value=value, used_bars=used, data_gap=gap)

    def _eval_node(
        self,
        node: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        rule_params: Mapping[str, object],
    ) -> tuple[str, list[tuple[str, datetime]], bool]:
        op = str(node.get("op") or "")
        if op in ("AND", "OR"):
            args = node.get("args")
            if not isinstance(args, list) or not args:
                return UNKNOWN, [], False
            used: list[tuple[str, datetime]] = []
            gap = False
            values: list[str] = []
            for arg in args:
                if not isinstance(arg, dict):
                    return UNKNOWN, used, gap
                value, child_used, child_gap = self._eval_node(arg, symbol, event_ts, rule_params)
                values.append(value)
                used.extend(child_used)
                gap = gap or child_gap
            if op == "AND":
                if FALSE in values:
                    return FALSE, used, gap
                if UNKNOWN in values:
                    return UNKNOWN, used, gap
                return TRUE, used, gap
            if TRUE in values:
                return TRUE, used, gap
            if UNKNOWN in values:
                return UNKNOWN, used, gap
            return FALSE, used, gap
        if op == "NOT":
            arg = node.get("arg")
            if not isinstance(arg, dict):
                return UNKNOWN, [], False
            value, used, gap = self._eval_node(arg, symbol, event_ts, rule_params)
            if value == UNKNOWN:
                return UNKNOWN, used, gap
            return (FALSE if value == TRUE else TRUE), used, gap
        if op != "CMP":
            return UNKNOWN, [], False
        cmp_op = str(node.get("cmp") or "")
        left_node = node.get("left")
        right_node = node.get("right")
        if not isinstance(left_node, dict) or not isinstance(right_node, dict):
            return UNKNOWN, [], False
        need_prev = cmp_op in ("CROSS_OVER", "CROSS_UNDER")
        left, left_prev, left_used, left_missing = self._operand(
            left_node, symbol, event_ts, need_prev=need_prev, rule_params=rule_params
        )
        right, right_prev, right_used, right_missing = self._operand(
            right_node, symbol, event_ts, need_prev=need_prev, rule_params=rule_params
        )
        used = [*left_used, *right_used]
        gap = left_missing == "gap" or right_missing == "gap"
        if left_missing or right_missing:
            return UNKNOWN, used, gap
        if need_prev:
            if left_prev is None or right_prev is None:
                return UNKNOWN, used, gap
            if not all(isinstance(item, Decimal) for item in (left, right, left_prev, right_prev)):
                return UNKNOWN, used, gap
            assert isinstance(left, Decimal) and isinstance(right, Decimal)
            assert isinstance(left_prev, Decimal) and isinstance(right_prev, Decimal)
            if cmp_op == "CROSS_OVER":
                value = TRUE if left > right and left_prev <= right_prev else FALSE
            else:
                value = TRUE if left < right and left_prev >= right_prev else FALSE
            return value, used, gap
        return _compare(cmp_op, left, right), used, gap

    def _operand(
        self,
        operand: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        *,
        need_prev: bool,
        rule_params: Mapping[str, object],
    ) -> tuple[Decimal | str, Decimal | str | None, list[tuple[str, datetime]], str | None]:
        kind = str(operand.get("kind") or "")
        used: list[tuple[str, datetime]] = []
        previous: Decimal | None = None
        if kind == "BAR_FIELD":
            tf = str(operand.get("tf") or "")
            field_name = str(operand.get("field") or "")
            offset = _as_int(operand.get("offset"))
            current, missing = self._bar_field(symbol, tf, field_name, event_ts, offset, used)
            if need_prev and missing is None:
                previous, _ = self._bar_field(symbol, tf, field_name, event_ts, offset + 1, used)
            if current is None:
                return ZERO, None, used, missing or "insufficient"
            return current, previous, used, missing
        if kind == "INDICATOR":
            tf = str(operand.get("tf") or "")
            name = str(operand.get("name") or "")
            params = operand.get("params") or {}
            offset = _as_int(operand.get("offset"))
            if not isinstance(params, dict):
                return ZERO, None, [], "insufficient"
            series = self._series.get(self._series_key(symbol, tf, name, {str(k): v for k, v in params.items()}))
            if series is None:
                return ZERO, None, [], "insufficient"
            current, close_ts = series.value_at(event_ts, offset)
            if close_ts is not None:
                used.append((tf, close_ts))
            missing = None
            if current is None:
                missing = "insufficient"
            elif self._stale(tf, event_ts, series.latest_close_ts(event_ts)):
                missing = "gap"
            if need_prev and missing is None:
                previous, prev_close_ts = series.value_at(event_ts, offset + 1)
                if prev_close_ts is not None:
                    used.append((tf, prev_close_ts))
                if previous is None:
                    missing = "insufficient"
            if current is None:
                return ZERO, previous, used, missing
            return current, previous, used, missing
        if kind == "VOLUME_RATIO":
            tf = str(operand.get("tf") or "")
            period = _as_int(operand.get("period"))
            series = self._series.get(self._series_key(symbol, tf, "volume_ma", {"period": period}))
            if series is None:
                return ZERO, None, [], "insufficient"
            bar, missing = self._latest_bar(symbol, tf, event_ts, 0)
            current = None
            if bar is not None:
                used.append((tf, bar.ts + timedelta(minutes=timeframe_minutes(tf))))
                ma, ma_close_ts = series.value_at(event_ts, 0)
                if ma_close_ts is not None:
                    used.append((tf, ma_close_ts))
                if ma is not None and ma > ZERO:
                    current = Decimal(bar.volume) / ma
                else:
                    missing = "insufficient"
            elif missing is None:
                missing = "insufficient"
            if need_prev and missing is None:
                prev_bar, _ = self._latest_bar(symbol, tf, event_ts, 1)
                prev_ma, prev_ma_ts = series.value_at(event_ts, 1)
                if prev_bar is not None and prev_ma is not None and prev_ma > ZERO:
                    previous = Decimal(prev_bar.volume) / prev_ma
                    used.append((tf, prev_bar.ts + timedelta(minutes=timeframe_minutes(tf))))
                    if prev_ma_ts is not None:
                        used.append((tf, prev_ma_ts))
                else:
                    missing = "insufficient"
            if current is None:
                return ZERO, previous, used, missing
            return current, previous, used, missing
        if kind == "CONST":
            parsed = as_decimal(operand.get("value"))
            if parsed is None:
                return ZERO, None, [], "insufficient"
            return parsed, parsed, [], None
        if kind == "PARAM":
            name = str(operand.get("name") or "")
            value = rule_params.get(name)
            if value is None:
                value = self._top_params.get(name)
            if value is None:
                field_schema = self._params_schema.get(name)
                value = field_schema.get("default") if field_schema else None
            if value is None:
                return ZERO, None, [], "insufficient"
            parsed = as_decimal(value)
            if parsed is not None:
                return parsed, parsed, [], None
            return str(value), str(value), [], None
        if kind == "POSITION":
            field_name = str(operand.get("field") or "")
            value = self._position_value(symbol, field_name)
            return value, value, [], None
        return ZERO, None, [], "insufficient"

    def _bar_field(
        self,
        symbol: str,
        tf: str,
        field_name: str,
        event_ts: datetime,
        offset: int,
        used: list[tuple[str, datetime]],
    ) -> tuple[Decimal | None, str | None]:
        bar, missing = self._latest_bar(symbol, tf, event_ts, offset)
        if bar is None:
            return None, missing or "insufficient"
        used.append((tf, bar.ts + timedelta(minutes=timeframe_minutes(tf))))
        value = getattr(bar, field_name, None)
        if value is None:
            return None, "insufficient"
        return Decimal(value), None

    def _latest_bar(self, symbol: str, tf: str, event_ts: datetime, offset: int) -> tuple[Bar | None, str | None]:
        bars = self._closed.get((symbol, tf))
        if not bars:
            return None, "insufficient"
        timestamps = self._closed_ts[(symbol, tf)]
        pos = bisect_right(timestamps, event_ts)
        index = pos - 1 - offset
        if index < 0:
            return None, "insufficient"
        if offset == 0 and self._stale(tf, event_ts, timestamps[index]):
            return None, "gap"
        return bars[index], None

    def _stale(self, tf: str, event_ts: datetime, close_ts: datetime | None) -> bool:
        if close_ts is None:
            return True
        gap = timedelta(minutes=STALE_GAP_MULTIPLIER * timeframe_minutes(tf))
        return event_ts - close_ts > gap

    def _position_value(self, symbol: str, field_name: str) -> Decimal | str:
        ownership = self._ownership.get(symbol)
        if field_name == "ownership_rule":
            return ownership.rule_id if ownership is not None else ""
        if field_name == "quantity":
            return ownership.remaining_qty if ownership is not None else ZERO
        if field_name == "net_direction":
            if ownership is None:
                return ZERO
            return Decimal("1") if ownership.direction == "LONG" else Decimal("-1")
        if field_name == "unrealized_pct":
            if ownership is None:
                return ZERO
            position = self._positions.get(ownership.contract)
            price = self._last_prices.get(symbol)
            if position is None or price is None or position.avg_price == ZERO:
                return ZERO
            diff = price - position.avg_price
            if position.direction is Direction.SHORT:
                diff = -diff
            return diff / position.avg_price * Decimal("100")
        return ZERO

    def _record_lookahead(
        self,
        event_ts: datetime,
        symbol: str,
        rule_id: str,
        timeframe: str,
        used_bars: Sequence[tuple[str, datetime]],
    ) -> None:
        self._lookahead_checks += len(used_bars)
        for tf, close_ts in used_bars:
            if close_ts <= event_ts:
                continue
            violation = {
                "symbol": symbol,
                "rule_id": rule_id,
                "timeframe": tf,
                "event_ts": event_ts,
                "bar_close_ts": close_ts,
                "evaluated_timeframe": timeframe,
            }
            if len(self._lookahead_violations) < MAX_LOOKAHEAD_VIOLATIONS:
                self._lookahead_violations.append(violation)
            if self._lookahead_enabled:
                raise LookaheadViolation(
                    f"读取未来 bar：{symbol} {tf} close_ts={close_ts.isoformat()} > event_ts={event_ts.isoformat()}",
                    violations=self._lookahead_violations,
                )
