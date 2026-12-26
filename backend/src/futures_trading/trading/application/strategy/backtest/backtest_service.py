"""回测任务服务：PG 任务状态 + Redis 队列/进度/取消 + 产物落盘。

API 只负责创建任务/查询/取消；实际回测由 backtest_worker 进程执行。
队列用 Redis List（LPUSH + BRPOP，FIFO），进度/取消用独立 key，避免
高频写 PG。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import redis as redis_sync
import redis.asyncio as redis_async
from sqlalchemy import delete, select

from .....common import instrument_eligibility
from .....common.beijing_time import to_cst
from .....common.errors import ValidationError
from .....common.instrument_registry import NO_SOURCE_SYMBOLS as _NO_SOURCE_SYMBOLS
from .....common.instrument_registry import get_instrument
from .....common.instrument_registry import known_symbols as _known_symbols
from .....common.market_data_dto import Bar
from .....common.settings import settings
from .....common.trading_calendar import ensure_cache_readable, trading_day_of
from .....platform.sandbox import SandboxLimits, build_sandbox_command, sandbox_preexec
from .....strategy_sdk import load_strategy, validate_strategy_code
from ....domain.service.cost_model import CostModel
from ....domain.service.risk_engine import RiskLimits
from ....domain.strategy_contract import StrategyContractViolation
from ....domain.strategy_ir.validator import validate_ir
from ....domain.strategy_plan.validator import validate_plan
from ....domain.universe import UniverseError, auto_universe_policy, normalize_auto_universe
from ....infrastructure.backtest.backtest_store import save_equity_curve
from ....infrastructure.backtest.timeline_store import delete_timeline, save_timeline
from ....infrastructure.market_data.contract_chain import load_contract_map
from ....infrastructure.market_data.parquet_store import DATA_ROOT, list_symbols, load_bars
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import BacktestRun, BacktestTrade
from ...account import ensure_backtest_create
from ...roll import DEFAULT_ROLL_ADJUST, RollBook, RollEvent, validate_roll_adjust
from ...settlement import build_backtest_cost_model
from ..live.strategy_ir_runtime import IrRuntime
from ..live.strategy_ir_validate import available_data_symbols, missing_data_coverage
from ..live.strategy_runtime import ROLL_ORDER_ID_PREFIXES, StrategyRuntime
from .engine import BacktestCancelled
from .ir_backtest import IrBacktestConfig, IrBacktestEngine, build_ir_report
from .rolling_backtest import run_rolling_backtest_job
from .rolling_store import delete_universe_timeline, save_universe_timeline
from .runner import BacktestReport
from .strategy_backtest import MultiPeriodBacktestConfig, MultiPeriodBacktestEngine, build_strategy_report

QUEUE_KEY = f"{settings.redis_key_prefix}:backtest:jobs"
_KEY_TTL = 7 * 24 * 3600
MAX_RETRIES = 3
# F-15：刚创建的任务在 create_run→enqueue 之间短暂为 PENDING/未入队；
# 启动扫描只接管超过该宽限期的孤儿 PENDING，避免与 API 正常入队竞争。
ORPHAN_PENDING_GRACE_SECONDS = 60


def _key(kind: str, run_id: str) -> str:
    return f"{settings.redis_key_prefix}:backtest:{kind}:{run_id}"


def _parse_ts(value: object, fallback: datetime | None = None) -> datetime:
    """报告时间 → 带时区 datetime；无时区按项目本地时区解释。"""
    if isinstance(value, datetime):
        moment = value
    elif value:
        moment = datetime.fromisoformat(str(value))
    else:
        return fallback or datetime.now(UTC)
    return to_cst(moment)


def _interval_minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def _parse_optional_date(value: object, field: str) -> date | None:
    """请求中的可选 ISO 日期（YYYY-MM-DD）；空值 → None，非法 → ValidationError。"""
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationError(f"{field} 日期格式非法，应为 YYYY-MM-DD") from exc


def _parse_optional_member_limit(value: object) -> int | None:
    """解析 auto 回测冻结的成员数上限；None 表示旧任务/无上限。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValidationError("member_limit 必须是非负整数")
    try:
        parsed = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValidationError("member_limit 必须是非负整数") from exc
    if parsed < 0:
        raise ValidationError("member_limit 必须是非负整数")
    return parsed


@dataclass(frozen=True)
class BacktestJobSpec:
    """一次回测请求的不可变快照。"""

    symbols: tuple[str, ...]
    interval: str
    params: dict[str, Any]
    risk_per_trade_pct: Decimal
    stop_multiplier: Decimal
    initial_capital: Decimal
    # 风控软阈值（RiskEngine 规则本身不可关闭；只允许在 (0, 1] 内调阈值）。
    # 研究/PDF 对齐探针可传 1.0 近似停用熔断（仍保留规则），默认值与
    # RiskLimits 默认一致；旧任务快照缺字段回落默认。
    risk_daily_loss_limit_pct: Decimal = Decimal("0.02")
    risk_slice_drawdown_limit_pct: Decimal = Decimal("0.15")
    risk_portfolio_drawdown_limit_pct: Decimal = Decimal("0.10")
    strategy_id: str | None = None
    strategy_name: str = ""
    strategy_version: int = 1
    strategy_code: str | None = None
    signal_intervals: tuple[str, ...] = ()
    execution_interval: str = "1m"
    # IR 版本回测走独立引擎；LEGACY 不可进入（router 门禁）。
    strategy_kind: str | None = None
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    plan_hash: str | None = None
    compiled_hash: str | None = None
    # R-11.3：可选回测日期范围（自然日、含起止）；None 表示沿用全部历史。
    start_date: date | None = None
    end_date: date | None = None
    # B-5：指标序列后复权口径。API 默认 ratio 与引擎默认一致；旧任务快照
    # 没有该字段时 from_dict 回落 ratio，保证重跑行为不漂移。
    roll_adjust: str = DEFAULT_ROLL_ADJUST
    # 预热：start_date 前额外加载 N 根已闭合 bar 到 ctx.bars/history，不触发
    # on_bar、不参与撮合/权益；默认 0 保持旧任务逐位复现。仅 CODE 回测生效。
    warmup_bars: int = 0
    # 滚动名单（auto_turnover）：版本 plan 冻结的规范化 policy；static/旧快照 None。
    # auto 时 symbols 必须为空，回测品种由 worker 解析时间轴得到（不是请求输入）。
    universe_policy: dict[str, Any] | None = None
    # auto：创建任务时按策略 owner 的 max_symbols_per_instance 冻结的成员上限；
    # None 表示无上限（旧任务/直接调用）。backtest 按该上限截取每日前 N 个成员。
    member_limit: int | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BacktestJobSpec:
        raw_plan = raw.get("plan") if isinstance(raw.get("plan"), dict) else None
        raw_policy = raw.get("universe_policy")
        auto_policy: dict[str, Any] | None
        if raw_policy is not None:
            # 非法 auto policy 保留稳定 UNIVERSE_* 码（路由映射 422），不静默回退 static。
            auto_policy = normalize_auto_universe(raw_policy, path="/universe_policy")
        elif raw_plan is not None and auto_universe_policy(raw_plan) is not None:
            # 旧/直连调用只带 PLAN 时从冻结 plan 推导 auto policy（static plan 结果 None）。
            auto_policy = normalize_auto_universe(auto_universe_policy(raw_plan), path="/plan/universe")
        else:
            auto_policy = None
        symbols = tuple(dict.fromkeys(str(symbol) for symbol in (raw.get("symbols") or [])))
        if auto_policy is not None:
            if symbols:
                raise UniverseError(
                    "UNIVERSE_SYMBOLS_FORBIDDEN",
                    "自动跟踪回测不接受客户端品种列表（symbols 必须省略或为空）",
                    context={"symbols": list(symbols)},
                )
        elif not symbols:
            raise ValidationError("回测品种不能为空")
        roll_adjust = validate_roll_adjust(raw.get("roll_adjust") or DEFAULT_ROLL_ADJUST)
        kind = raw.get("strategy_kind")
        raw_risk_limits_value = raw.get("risk_limits")
        raw_risk_limits: dict[str, Any] = raw_risk_limits_value if isinstance(raw_risk_limits_value, dict) else {}
        try:
            return cls(
                symbols=symbols,
                interval=str(raw.get("interval") or "day"),
                params=dict(raw.get("params") or {}),
                risk_per_trade_pct=Decimal(str(raw.get("risk_per_trade_pct", "0.01"))),
                stop_multiplier=Decimal(str(raw.get("stop_multiplier", "2"))),
                initial_capital=Decimal(str(raw.get("initial_capital", "1000000"))),
                risk_daily_loss_limit_pct=Decimal(str(raw_risk_limits.get("daily_loss_limit_pct", "0.02"))),
                risk_slice_drawdown_limit_pct=Decimal(str(raw_risk_limits.get("slice_drawdown_limit_pct", "0.15"))),
                risk_portfolio_drawdown_limit_pct=Decimal(
                    str(raw_risk_limits.get("portfolio_drawdown_limit_pct", "0.10"))
                ),
                strategy_id=raw.get("strategy_id") or None,
                strategy_name=str(raw.get("strategy_name") or ""),
                strategy_version=int(raw.get("strategy_version") or 1),
                strategy_code=raw.get("strategy_code"),
                signal_intervals=tuple(str(x) for x in (raw.get("signal_intervals") or [])),
                execution_interval=str(raw.get("execution_interval") or "1m"),
                strategy_kind=str(kind).upper() if kind else None,
                plan=dict(raw["plan"]) if isinstance(raw.get("plan"), dict) else None,
                ir=dict(raw["ir"]) if isinstance(raw.get("ir"), dict) else None,
                plan_hash=raw.get("plan_hash") or None,
                compiled_hash=raw.get("compiled_hash") or None,
                start_date=_parse_optional_date(raw.get("start_date"), "start_date"),
                end_date=_parse_optional_date(raw.get("end_date"), "end_date"),
                roll_adjust=roll_adjust,
                warmup_bars=int(raw.get("warmup_bars") or 0),
                universe_policy=auto_policy,
                member_limit=_parse_optional_member_limit(raw.get("member_limit")),
            )
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise ValidationError(f"回测参数格式错误：{exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "symbols": list(self.symbols),
            "interval": self.interval,
            "params": dict(self.params),
            "risk_per_trade_pct": str(self.risk_per_trade_pct),
            "stop_multiplier": str(self.stop_multiplier),
            "initial_capital": str(self.initial_capital),
            "risk_limits": {
                "daily_loss_limit_pct": str(self.risk_daily_loss_limit_pct),
                "slice_drawdown_limit_pct": str(self.risk_slice_drawdown_limit_pct),
                "portfolio_drawdown_limit_pct": str(self.risk_portfolio_drawdown_limit_pct),
            },
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "strategy_version": self.strategy_version,
            "strategy_code": self.strategy_code,
            "signal_intervals": list(self.signal_intervals),
            "execution_interval": self.execution_interval,
            "strategy_kind": self.strategy_kind,
            "plan": self.plan,
            "ir": self.ir,
            "plan_hash": self.plan_hash,
            "compiled_hash": self.compiled_hash,
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "roll_adjust": self.roll_adjust,
            "warmup_bars": self.warmup_bars,
        }
        # static 请求快照字节级保持原样（不追加 universe_policy 键）；auto 才写。
        if self.universe_policy is not None:
            data["universe_policy"] = dict(self.universe_policy)
        if self.universe_policy is not None and self.member_limit is not None:
            data["member_limit"] = int(self.member_limit)
        return data

    def interval_minutes(self) -> int:
        try:
            return _interval_minutes(self.interval)
        except ValueError as exc:
            raise ValidationError(f"不支持的周期：{self.interval}") from exc

    def validate(self) -> None:
        """创建/执行任务时校验：参数有效、数据覆盖、快照 hash 一致。"""
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError("起始日期不能晚于结束日期")
        if self.universe_policy is not None:
            try:
                normalized_policy = normalize_auto_universe(self.universe_policy, path="/universe_policy")
            except UniverseError:
                raise
            if normalized_policy != self.universe_policy:
                raise UniverseError(
                    "UNIVERSE_POLICY_INVALID",
                    "universe_policy 必须是已规范化的 auto policy",
                    path="/universe_policy",
                )
            if self.start_date is None or self.end_date is None:
                raise UniverseError(
                    "ROLLING_BACKTEST_RANGE_REQUIRED",
                    "自动跟踪回测必须指定 start_date 和 end_date",
                    path="/start_date",
                )
            if self.symbols:
                raise UniverseError(
                    "UNIVERSE_SYMBOLS_FORBIDDEN",
                    "自动跟踪回测不接受客户端品种列表（symbols 必须省略或为空）",
                    context={"symbols": list(self.symbols)},
                )
            if self.member_limit is not None and self.member_limit < 0:
                raise ValidationError("member_limit 必须是非负整数")
            if self.plan is not None:
                plan_auto = auto_universe_policy(self.plan)
                if plan_auto is not None and plan_auto != self.universe_policy:
                    raise StrategyContractViolation(
                        "UNIVERSE_POLICY_INVALID",
                        "回测请求的跟踪条件与版本冻结 PLAN 不一致",
                        path="/universe_policy",
                        expected=plan_auto,
                        actual=self.universe_policy,
                    )
        if self.warmup_bars < 0 or self.warmup_bars > 1000:
            raise ValidationError("warmup_bars 必须在 0～1000 之间")
        if self.warmup_bars > 0 and self.start_date is None:
            raise ValidationError("warmup_bars 需要同时指定 start_date（预热只取 start_date 前历史）")
        if self.warmup_bars > 0 and self.strategy_kind == "IR" and self.universe_policy is None:
            raise ValidationError("warmup_bars 仅支持 CODE 回测；IR 通过自身评估周期处理历史")
        if self.initial_capital <= 0:
            raise ValidationError("初始资金必须为正")
        if not (Decimal("0") < self.risk_per_trade_pct <= Decimal("1")):
            raise ValidationError("单笔风险比例必须在 (0, 1] 区间")
        if self.stop_multiplier <= 0:
            raise ValidationError("止损倍数必须为正")
        for field, value in (
            ("daily_loss_limit_pct", self.risk_daily_loss_limit_pct),
            ("slice_drawdown_limit_pct", self.risk_slice_drawdown_limit_pct),
            ("portfolio_drawdown_limit_pct", self.risk_portfolio_drawdown_limit_pct),
        ):
            if not (Decimal("0") < value <= Decimal("1")):
                raise ValidationError(f"risk_limits.{field} 必须在 (0, 1] 区间")
        validate_roll_adjust(self.roll_adjust)
        if self.strategy_kind == "IR":
            self._validate_ir_spec()
            return
        if self.strategy_kind not in (None, "CODE"):
            raise StrategyContractViolation(
                "LEGACY_BACKTEST_READONLY",
                "只有 IR/CODE 版本可以回测",
                strategy_kind=self.strategy_kind,
            )
        intervals = list(self.signal_intervals) or [self.interval]
        if self.execution_interval not in {"1m", "3m", "5m", "15m", "30m", "60m"}:
            raise ValidationError(f"不支持的执行周期：{self.execution_interval}")
        if self.strategy_code:
            # CODE 回测与 CODE 实盘共用同一套 SDK（CodeContext/open-close-cancel）。
            validate_strategy_code(self.strategy_code)
            intervals = list(self.signal_intervals) or ["15m"]
        for interval in intervals:
            available = set(list_symbols(interval))
            missing = [symbol for symbol in self.symbols if symbol not in available]
            if missing:
                raise ValidationError(f"品种 {missing} 无 {interval} 历史数据（先导入行情或换周期）")
        execution_available = set(list_symbols(self.execution_interval))
        missing_exec = [symbol for symbol in self.symbols if symbol not in execution_available]
        if missing_exec:
            raise ValidationError(f"品种 {missing_exec} 无 {self.execution_interval} 执行数据")
        for symbol in self.symbols:
            try:
                get_instrument(symbol)
            except KeyError as exc:
                raise ValidationError(f"未注册品种：{symbol}") from exc

    def _validate_ir_spec(self) -> None:
        """IR 快照校验：PLAN↔IR 一致、hash 一致、数据覆盖完整（fail-closed）。"""
        if self.plan is None or self.ir is None:
            raise StrategyContractViolation(
                "IR_INVALID",
                "IR 回测缺少 PLAN/IR 快照",
                path="/ir",
            )
        plan_result = validate_plan(self.plan, mode="ir")
        ir_result = validate_ir(self.ir, plan=plan_result.normalized_plan)
        if not self.plan_hash or not self.compiled_hash:
            raise StrategyContractViolation(
                "IR_SNAPSHOT_MISMATCH",
                "IR 回测缺少 PLAN/IR 快照 hash，拒绝运行",
                path="/plan_hash",
            )
        if self.plan_hash != plan_result.plan_hash:
            raise StrategyContractViolation(
                "PLAN_HASH_MISMATCH",
                "PLAN 快照 hash 与版本不一致，拒绝回测",
                path="/plan_hash",
                expected=plan_result.plan_hash,
                actual=self.plan_hash,
            )
        if self.compiled_hash != ir_result.compiled_hash:
            raise StrategyContractViolation(
                "IR_SNAPSHOT_MISMATCH",
                "IR 快照编译 hash 与版本不一致，拒绝回测",
                path="/compiled_hash",
                expected=ir_result.compiled_hash,
                actual=self.compiled_hash,
            )
        plan = plan_result.normalized_plan
        auto = self.universe_policy is not None
        planned_symbols: list[str] = []
        if auto:
            plan_auto = auto_universe_policy(plan)
            if plan_auto != self.universe_policy:
                raise StrategyContractViolation(
                    "UNIVERSE_POLICY_INVALID",
                    "IR 回测跟踪条件必须与 PLAN universe 完全一致",
                    path="/universe_policy",
                    expected=plan_auto,
                    actual=self.universe_policy,
                )
            if list(self.symbols):
                raise UniverseError(
                    "UNIVERSE_SYMBOLS_FORBIDDEN",
                    "自动跟踪回测不接受客户端品种列表（symbols 必须省略或为空）",
                    context={"symbols": list(self.symbols)},
                )
        else:
            planned_symbols = [str(symbol) for symbol in plan["universe"]["symbols"]]
            if list(self.symbols) != planned_symbols:
                raise StrategyContractViolation(
                    "IR_INVALID",
                    "IR 回测品种必须与 PLAN universe 完全一致",
                    path="/symbols",
                    expected=planned_symbols,
                    actual=list(self.symbols),
                )
        planned_intervals = {str(tf) for tf in plan["timeframes"]["evaluation"]}
        if set(self.signal_intervals) != planned_intervals:
            raise StrategyContractViolation(
                "IR_INVALID",
                "IR 回测 evaluation 周期必须与 PLAN 一致",
                path="/signal_intervals",
                expected=sorted(planned_intervals),
                actual=list(self.signal_intervals),
            )
        if self.execution_interval != str(plan["timeframes"]["execution"]):
            raise StrategyContractViolation(
                "IR_EXECUTION_TIMEFRAME_INVALID",
                "IR 回测执行周期必须与 PLAN 一致",
                path="/execution_interval",
                expected=plan["timeframes"]["execution"],
                actual=self.execution_interval,
            )
        if auto:
            # auto：required_data 为空是“动态全量”语义（dynamic_required_data=True），
            # 不得当“无需数据”；日线严格窗口由 worker 时间轴逐日评估，分钟数据
            # 只对曾 active/exit-only 的品种惰性加载，缺失按无 bar 处理（数据不足排除）。
            if ir_result.dynamic_required_data is not True:
                raise StrategyContractViolation(
                    "IR_INVALID",
                    "auto_turnover IR 必须声明动态数据（dynamic_required_data=true）",
                    path="/universe",
                )
        else:
            required = ir_result.required_data
            timeframes = {item["timeframe"] for item in required}
            available = available_data_symbols(timeframes)
            missing = missing_data_coverage(required, available)
            if missing:
                raise StrategyContractViolation(
                    "IR_DATA_COVERAGE_MISSING",
                    "IR 回测所需行情缺失，不允许静默换周期",
                    missing=missing,
                )
            for symbol in planned_symbols:
                try:
                    get_instrument(symbol)
                except KeyError as exc:
                    raise StrategyContractViolation(
                        "IR_REFERENCE_UNKNOWN",
                        f"未注册品种：{symbol}",
                        symbol=symbol,
                    ) from exc


def _range_label(start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.isoformat()} 至 {end.isoformat()}"
    if start:
        return f"{start.isoformat()} 起"
    return f"{end.isoformat()} 前" if end else "全部历史"


def _filter_bars_by_day(bars: list[Bar], start: date | None, end: date | None) -> list[Bar]:
    """按 ``bar.ts`` 的自然日过滤（含起止日，R-11.3）；无日期不过滤。"""
    if start is None and end is None:
        return bars
    return [bar for bar in bars if (start is None or bar.ts.date() >= start) and (end is None or bar.ts.date() <= end)]


# R-11.3：过滤后至少 2 根才能形成“本根出信号 → 下一根 open 成交”的可运行区间。
MIN_BARS_IN_RANGE = 2


def _load_bars_in_range(
    symbol: str,
    interval: str,
    start_date: date | None,
    end_date: date | None,
    *,
    data_label: str = "历史数据",
) -> list[Bar]:
    """读取并按自然日区间过滤；无数据/不足给明确 ValidationError。

    有日期范围时走 ``load_bars_range`` 下推过滤，避免为 1m 历史整份反序列化；
    无范围时保持全量读取。
    """
    if start_date is not None or end_date is not None:
        start_dt = datetime.combine(start_date, time.min) if start_date is not None else datetime(1970, 1, 1)
        end_dt = (
            datetime.combine(end_date + timedelta(days=1), time.min)
            if end_date is not None
            else datetime.now() + timedelta(days=2)
        )
        loaded = load_bars(symbol, interval, start=start_dt, end=end_dt)
    else:
        loaded = load_bars(symbol, interval)
    if not loaded:
        raise ValidationError(f"品种 {symbol} 无 {interval} {data_label}")
    if start_date is None and end_date is None:
        return loaded
    span = _range_label(start_date, end_date)
    filtered = _filter_bars_by_day(loaded, start_date, end_date)
    if not filtered:
        raise ValidationError(f"品种 {symbol} 在 {span} 内无 {interval} {data_label}")
    if len(filtered) < MIN_BARS_IN_RANGE:
        raise ValidationError(
            f"品种 {symbol} 在 {span} 内 {interval} {data_label}不足"
            f"（{len(filtered)} 根，至少需要 {MIN_BARS_IN_RANGE} 根）"
        )
    return filtered


def _load_range_bars(
    symbol: str,
    interval: str,
    spec: BacktestJobSpec,
    *,
    data_label: str = "历史数据",
) -> list[Bar]:
    """按任务 spec 的日期区间加载行情（CODE 回测路径保持原签名）。"""
    return _load_bars_in_range(
        symbol,
        interval,
        spec.start_date,
        spec.end_date,
        data_label=data_label,
    )


WARMUP_BARS_MAX = 1000


def _warmup_lookback_days(interval: str, bars: int) -> int:
    """为 N 根预热 bar 估算自然日回看窗口（含周末/假期缓冲）。"""
    if interval == "day":
        return bars * 2 + 30
    minutes = _interval_minutes(interval)
    per_day = max(1, 360 // minutes)
    return (bars + per_day - 1) // per_day + 20


def _load_warmup_bars(
    symbol: str,
    interval: str,
    spec: BacktestJobSpec,
    *,
    roll_book: RollBook,
    contract_map: Any = None,
) -> list[Bar]:
    """加载 start_date 前最后 N 根已闭合信号 bar，并按同一口径复权/映射合约。

    仅用于 ``runtime.preload``（ctx.bars/history 预热）；不加入 signal_bars/
    execution_bars 时间轴，因此不会调用 on_bar、不会产生信号/成交。没有
    start_date 前历史时返回空列表（例如 start_date 即数据最早日）。
    """
    if spec.warmup_bars <= 0 or spec.start_date is None:
        return []
    start_date = spec.start_date
    lookback = _warmup_lookback_days(interval, spec.warmup_bars)
    warmup_start = start_date - timedelta(days=lookback)
    start_dt = datetime.combine(start_date, time.min)
    warmup_start_dt = datetime.combine(warmup_start, time.min)
    loaded = load_bars(symbol, interval, start=warmup_start_dt, end=start_dt) or []
    before = [bar for bar in loaded if bar.ts.date() < start_date]
    if not before:
        return []
    selected = before[-spec.warmup_bars :]
    adjusted = roll_book.adjust_bars(selected, mode=spec.roll_adjust)
    if contract_map is not None:
        adjusted = contract_map.apply_to_bars(adjusted, symbol)
    return adjusted


async def create_run(
    spec: BacktestJobSpec,
    *,
    owner_id: int | None = None,
    enforce_quota: bool = False,
) -> str:
    """创建 PENDING 任务并返回 run_id。"""
    spec.validate()
    run_id = f"bt-{uuid.uuid4().hex[:12]}"
    now = datetime.now(UTC)
    async with database.session() as session:
        if owner_id is not None and enforce_quota:
            await ensure_backtest_create(session, owner_id)
        session.add(
            BacktestRun(
                run_id=run_id,
                owner_id=owner_id,
                strategy_id=spec.strategy_id or "",
                param_version=spec.strategy_version,
                universe=list(spec.symbols),
                interval_minutes=spec.interval_minutes(),
                start_date=now,
                end_date=now,
                status="PENDING",
                progress=0,
                cancel_requested=False,
                request=spec.to_dict(),
            )
        )
    return run_id


async def enqueue(run_id: str) -> None:
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.lpush(QUEUE_KEY, run_id)
    finally:
        await client.aclose()


async def read_progress(run_id: str, default: int = 0) -> int:
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(_key("progress", run_id))
        return int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    finally:
        await client.aclose()


async def request_cancel(run_id: str) -> str:
    """标记取消；PENDING 直接 CANCELLED 并移出队列。"""
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.set(_key("cancel", run_id), "1", ex=_KEY_TTL)
        await client.lrem(QUEUE_KEY, 0, run_id)
    finally:
        await client.aclose()

    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None:
            raise ValidationError(f"回测任务 {run_id} 不存在")
        if run.status == "PENDING":
            run.status = "CANCELLED"
            run.cancel_requested = True
            run.finished_at = datetime.now(UTC)
        elif run.status == "RUNNING":
            run.cancel_requested = True
        return run.status


async def claim_run(run_id: str) -> dict[str, Any] | None:
    """PENDING → RUNNING（返回请求快照）；已被取消/非 PENDING 返回 None。"""
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or run.status != "PENDING" or run.request is None:
            return None
        run.status = "RUNNING"
        run.started_at = datetime.now(UTC)
        run.progress = 0
        run.error = None
        return dict(run.request)


async def finish_run(run_id: str, report: BacktestReport) -> str:
    """写入摘要/成交明细与成功状态；取消请求优先于成功。"""
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None:
            raise ValidationError(f"回测任务 {run_id} 不存在")
        if run.cancel_requested or run.status == "CANCELLED":
            run.status = "CANCELLED"
            run.progress = await read_progress(run_id, run.progress)
            run.finished_at = datetime.now(UTC)
            return run.status

        curve = report.equity_curve
        now = datetime.now(UTC)
        if curve:
            run.start_date = _parse_ts(curve[0].get("ts"), now)
            run.end_date = _parse_ts(curve[-1].get("ts"), now)
        run.report = report.to_dict(include_equity=False, include_trades=False)
        run.status = "SUCCEEDED"
        run.progress = 100
        run.error = None
        run.finished_at = now

        # IR 时间线只落 data/backtest/{run_id}/timeline.parquet（run_job 负责），
        # 不写 strategy_state_events；实盘事件表不得用 instance_id=run_id 混入回测。
        await session.execute(delete(BacktestTrade).where(BacktestTrade.run_pk == run.id))
        for trade in report.trades:
            raw_fee_detail = trade.get("fee_detail")
            fee_detail = dict(raw_fee_detail) if isinstance(raw_fee_detail, dict) else None
            session.add(
                BacktestTrade(
                    run_pk=run.id,
                    symbol=str(trade.get("symbol", "")),
                    contract=str(trade.get("contract", "")),
                    direction=str(trade.get("direction", "")),
                    offset=str(trade.get("offset", "")),
                    quantity=Decimal(str(trade.get("quantity", 0))),
                    price=Decimal(str(trade.get("price", 0))),
                    commission=Decimal(str(trade.get("commission", 0))),
                    # RC-C2：逐笔滑点/手续费明细可空；旧报告/夹具无值保持 NULL。
                    slippage_cost=(
                        Decimal(str(trade["slippage_cost"])) if trade.get("slippage_cost") is not None else None
                    ),
                    fee_detail=fee_detail,
                    pnl=Decimal(str(trade["pnl"])) if trade.get("pnl") is not None else None,
                    ts=_parse_ts(trade.get("ts"), run.start_date),
                )
            )
        return run.status


async def fail_run(run_id: str, error: str) -> None:
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None:
            return
        if run.cancel_requested or run.status == "CANCELLED":
            run.status = "CANCELLED"
        else:
            run.status = "FAILED"
        run.error = error[-4000:]
        run.finished_at = datetime.now(UTC)


async def mark_cancelled(run_id: str) -> None:
    progress = await read_progress(run_id, 0)
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None:
            return
        run.status = "CANCELLED"
        run.cancel_requested = True
        run.progress = progress
        run.finished_at = datetime.now(UTC)


async def recover_interrupted() -> list[str]:
    """worker 启动时把遗留 RUNNING 任务自动重排（从零重跑）。

    回测是确定性的，重跑等价且比保存引擎/策略快照简单。最多重试
    MAX_RETRIES 次；取消过的任务直接 CANCELLED。
    """
    requeue: list[str] = []
    async with database.session() as session:
        runs = (await session.execute(select(BacktestRun).where(BacktestRun.status == "RUNNING"))).scalars().all()
        now = datetime.now(UTC)
        for run in runs:
            if run.cancel_requested:
                run.status = "CANCELLED"
                run.finished_at = now
                continue
            if run.retry_count >= MAX_RETRIES:
                run.status = "FAILED"
                run.error = f"worker 重启且自动重试已达 {MAX_RETRIES} 次"
                run.finished_at = now
                continue
            run.retry_count += 1
            run.status = "PENDING"
            run.progress = 0
            run.error = f"worker 重启，自动重试 {run.retry_count}/{MAX_RETRIES}"
            run.started_at = None
            run.finished_at = None
            requeue.append(run.run_id)
    return requeue


async def recover_pending_not_queued(
    *,
    queued: set[str],
    skip: set[str] | None = None,
    now: datetime | None = None,
    reason: str = "worker 启动发现未入队 PENDING",
) -> list[str]:
    """F-15：接管“PG 是 PENDING、Redis 队列里却没有消息”的孤儿任务。

    启动与运行期巡检共用：BRPOP 弹出后崩溃、Redis 重启/flush 会让任务永久
    卡 PENDING；这里按 ``created_at`` 超过宽限期的 PENDING 重新入队（取消的
    直接 CANCELLED，重试超限的 FAILED）。``queued`` 是当前队列内容，``skip``
    是本轮已由 ``recover_interrupted`` 处理过的 run_id，避免重复累计
    retry_count；``reason`` 只影响写回的错误文案，便于区分启动/巡检来源。
    """
    queued_ids = set(queued)
    skipped = set(skip or ())
    stamp = now or datetime.now(UTC)
    cutoff = stamp - timedelta(seconds=ORPHAN_PENDING_GRACE_SECONDS)
    requeue: list[str] = []
    async with database.session() as session:
        runs = (
            (
                await session.execute(
                    select(BacktestRun).where(
                        BacktestRun.status == "PENDING",
                        BacktestRun.created_at <= cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        for run in runs:
            if run.run_id in queued_ids or run.run_id in skipped:
                continue
            if run.cancel_requested:
                run.status = "CANCELLED"
                run.finished_at = stamp
                continue
            if run.retry_count >= MAX_RETRIES:
                run.status = "FAILED"
                run.error = f"任务未入队且自动重试已达 {MAX_RETRIES} 次"
                run.finished_at = stamp
                continue
            run.retry_count += 1
            run.progress = 0
            run.error = f"{reason}，自动重试 {run.retry_count}/{MAX_RETRIES}"
            requeue.append(run.run_id)
    return requeue


def _rolling_cost_symbols(policy: Mapping[str, Any]) -> list[str]:
    """auto 回测成本模型需要覆盖的候选品种：当前注册表 ∩ 所选准入分组（无行情源除外）。

    与日线评估的候选集合同口径；不依赖 catalog 文件（catalog 缺失由时间轴按
    全局失败日 degraded 处理）。任一候选缺成本 profile 仍 fail-closed（任务 FAILED）。
    """
    selected = {str(group) for group in (policy.get("eligibility_groups") or [])}
    no_source = {str(symbol).upper() for symbol in _NO_SOURCE_SYMBOLS}
    symbols: list[str] = []
    for symbol in _known_symbols():
        if symbol.upper() in no_source:
            continue
        group = instrument_eligibility.public_eligibility_group(
            instrument_eligibility.classify_exchange_eligibility(symbol)
        )
        if group in selected:
            symbols.append(symbol)
    return symbols


async def build_job_cost_model(raw: dict[str, Any]) -> CostModel:
    """worker 侧（async）为 IR/CODE 回测构建 CostModel；缺 profile 直接 FAILED。"""
    spec = BacktestJobSpec.from_dict(raw)
    symbols = list(spec.symbols)
    if spec.universe_policy is not None:
        symbols = _rolling_cost_symbols(spec.universe_policy)
    return await build_backtest_cost_model(
        symbols,
        spec.end_date or date.today(),
        start=spec.start_date,
    )


def run_job(
    run_id: str,
    raw: dict[str, Any],
    *,
    cost_model: CostModel | None = None,
) -> BacktestReport:
    """同步执行一次回测（worker 线程内）；进度/取消写 Redis。

    ``cost_model`` 由 worker 的 async 侧构建后传入；IR/CODE 回测缺失即
    fail-closed（任务 FAILED）。CODE 经纯数据快照进入 bwrap，不走旧默认值。
    """
    spec = BacktestJobSpec.from_dict(raw)
    client = redis_sync.from_url(settings.redis_url, decode_responses=True)
    progress_key = _key("progress", run_id)
    cancel_key = _key("cancel", run_id)
    client.set(progress_key, 0, ex=_KEY_TTL)

    def on_progress(pct: int) -> None:
        client.set(progress_key, pct, ex=_KEY_TTL)

    def is_cancelled() -> bool:
        return bool(client.exists(cancel_key))

    try:
        if spec.universe_policy is not None:
            # auto_turnover：先清旧 artifact/时间线，本次失败不留脏产物。
            delete_universe_timeline(run_id)
            if spec.strategy_kind == "IR":
                delete_timeline(run_id)
            report = _run_rolling_job(
                run_id,
                spec,
                cost_model=cost_model,
                progress_callback=on_progress,
                cancel_check=is_cancelled,
                artifact_sink=lambda payload: save_universe_timeline(run_id, payload),
            )
        elif spec.strategy_kind == "IR":
            # 重跑/重排前清理上次时间线；本次失败也不留下旧任务的脏时间线。
            delete_timeline(run_id)
            report = _run_ir_job(
                run_id,
                spec,
                cost_model=cost_model,
                progress_callback=on_progress,
                cancel_check=is_cancelled,
            )
        elif spec.strategy_code:
            report = _run_strategy_job(
                run_id,
                spec,
                cost_model=cost_model,
                progress_callback=on_progress,
                cancel_check=is_cancelled,
            )
        else:
            # 只有 IR/CODE 版本可执行；没有可执行版本的历史任务只读、不可重跑。
            raise ValidationError("回测缺少策略版本：只有 IR/CODE 版本可执行")
        if spec.strategy_kind == "IR":
            # 时间线是回测产物的一部分；空事件也会清理上次重跑的残留文件。
            save_timeline(run_id, report.timeline)
        save_equity_curve(
            run_id,
            [
                (_parse_ts(point.get("ts"), datetime.now(UTC)), Decimal(str(point.get("equity", 0))))
                for point in report.equity_curve
            ],
        )
        return report
    finally:
        client.close()


@dataclass(frozen=True)
class IrBacktestInputs:
    """IR 回测/扫描共用输入：行情、品种、合约标签、换月 book。"""

    bars: dict[tuple[str, str], list[Bar]]
    instruments: dict[str, Any]
    roll_book: RollBook
    contract_map: Any | None


def load_ir_backtest_inputs(
    required_data: Sequence[Mapping[str, str]],
    *,
    start_date: date | None,
    end_date: date | None,
    load_bar: Callable[[str, str], list[Bar]] | None = None,
) -> IrBacktestInputs:
    """按 IR ``required_data`` 加载行情/合约标签/区间换月（单次回测与扫描同源）。

    INV-S10-11：IR 扫描与 ``_run_ir_job`` 必须走同一加载顺序——先按区间读取
    ``(symbol, timeframe)`` bar，再用 contract_map 打真实合约标签，最后加载
    并按区间裁剪 ``RollBook``。``load_bar`` 仅供单测/回测注入；扫描传默认加载器。
    """
    if load_bar is not None:
        loader = load_bar
    else:

        def _default_loader(symbol: str, timeframe: str) -> list[Bar]:
            return _load_bars_in_range(
                symbol,
                timeframe,
                start_date,
                end_date,
                data_label=f"{timeframe} 数据",
            )

        loader = _default_loader

    bars: dict[tuple[str, str], list[Bar]] = {}
    instruments: dict[str, Any] = {}
    for item in required_data:
        symbol = str(item["symbol"])
        timeframe = str(item["timeframe"])
        bars[(symbol, timeframe)] = loader(symbol, timeframe)
        instruments.setdefault(symbol, get_instrument(symbol))
    try:
        contract_map = load_contract_map()
    except ValidationError:
        contract_map = None
    if contract_map is not None:
        # 与 CODE 回测同源：主连拼接序列打真实合约标签，IR 换月才能识别
        # ownership.contract == 事件 old_contract。
        bars = {key: contract_map.apply_to_bars(rows, key[0]) for key, rows in bars.items()}
    return IrBacktestInputs(
        bars=bars,
        instruments=instruments,
        roll_book=RollBook.load_default(DATA_ROOT).within(start_date, end_date),
        contract_map=contract_map,
    )


def _run_ir_job(
    run_id: str,
    spec: BacktestJobSpec,
    *,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None],
    cancel_check: Callable[[], bool],
) -> BacktestReport:
    """IR v1 回测：多周期多品种事件轴 + 单根执行窗口。"""
    if spec.plan is None or spec.ir is None:
        raise ValidationError("IR 回测缺少 PLAN/IR 快照")
    # worker 重排/重跑时也重新校验快照 hash 与数据覆盖，禁止绕过创建入口。
    spec.validate()
    plan_result = validate_plan(spec.plan, mode="ir")
    plan = plan_result.normalized_plan
    ir_result = validate_ir(spec.ir, plan=plan)
    ir = ir_result.normalized_ir
    inputs = load_ir_backtest_inputs(
        ir_result.required_data,
        start_date=spec.start_date,
        end_date=spec.end_date,
        load_bar=lambda symbol, timeframe: _load_range_bars(symbol, timeframe, spec, data_label=f"{timeframe} 数据"),
    )
    bars = inputs.bars
    runtime = IrRuntime(
        instance_id=run_id,
        ir=ir,
        plan=plan,
        bars=bars,
        instruments=inputs.instruments,
        initial_capital=spec.initial_capital,
        risk_per_trade_pct=spec.risk_per_trade_pct,
        cost_model=cost_model,
        lookahead_check=True,
    )
    # 换月默认 auto：与 IR/CODE 回测/实盘共用 RollPolicy（设计 §13 INV-ROLL-18）。
    engine = IrBacktestEngine(runtime, bars, roll_book=inputs.roll_book, roll_mode="auto")
    result = engine.run(
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )
    return build_ir_report(
        config=IrBacktestConfig(
            run_id=run_id,
            plan=plan,
            ir=ir,
            strategy_name=spec.strategy_name,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
            lookahead_check=True,
            roll_mode="auto",
            # B-5：IR 指标序列未接入后复权，报告显式记录实际 none 与请求值。
            roll_adjust="none",
            roll_adjust_requested=spec.roll_adjust,
        ),
        result=result,
    )


def _run_rolling_job(
    run_id: str,
    spec: BacktestJobSpec,
    *,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None],
    cancel_check: Callable[[], bool],
    artifact_sink: Callable[[dict[str, Any]], object] | None = None,
) -> BacktestReport:
    """auto_turnover 回测（IR/CODE）：共享时间轴/惰性重放/门禁，报告附 universe 摘要。

    ``artifact_sink``：父进程直接执行时写 ``data/backtest/{run_id}/``；CODE 在
    bwrap 沙箱执行时由沙箱 worker 注入“经 stdout 回传父进程落盘”的 sink。
    """
    spec.validate()
    if spec.universe_policy is None:
        raise ValidationError("缺少 auto_turnover universe_policy，拒绝走滚动回测路径")
    try:
        contract_map = load_contract_map()
    except ValidationError:
        contract_map = None
    if spec.strategy_kind == "IR":
        return run_rolling_backtest_job(
            run_id,
            spec,
            cost_model=cost_model,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            artifact_sink=artifact_sink,
            roll_book=_load_scoped_roll_book(spec),
            contract_map=contract_map,
        )
    if str(spec.params.get("roll_source", "") or "") == "raw_5m":
        # raw_5m 研究路径需要为全部候选预加载 5m 历史（与滚动流式边界冲突）；
        # auto 回测不静默退化为全候选加载，显式失败并提示使用默认主连数据源。
        raise ValidationError("自动跟踪回测暂不支持 params.roll_source=raw_5m（全候选加载与流式边界冲突）")
    roll_book = _load_scoped_roll_book(spec)
    warmup_roll_book = RollBook.load_default(DATA_ROOT).within(None, spec.end_date)
    return run_rolling_backtest_job(
        run_id,
        spec,
        cost_model=cost_model,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        artifact_sink=artifact_sink,
        roll_book=roll_book,
        warmup_roll_book=warmup_roll_book,
        contract_map=contract_map,
    )


def _load_scoped_roll_book(spec: BacktestJobSpec) -> RollBook:
    """加载换月事件并按回测日期区间裁剪（IR/CODE 回测同源）。

    事件文件损坏不再静默降级为空 book（否则换月全部丢失且报告显示“不适用”），
    直接抛 ``ValidationError`` 让任务 FAILED 并带出路径（设计 §4）。
    文件不存在时 ``RollBook.load`` 返回空 book，属数据缺省而非缺陷。
    """
    roll_book = RollBook.load_default(DATA_ROOT)
    # R-11.3：限定日期区间时只保留区间内换月，避免历史换月在首根 bar 被批量
    # 执行并 pause，同时让 roll_count/roll_events 统计与回测区间一致。
    return roll_book.within(spec.start_date, spec.end_date)


_REAL_MONTH_CONTRACT_RE = re.compile(r"^[a-z]+\d{3,4}$")


def _build_raw_5m_roll_books(
    symbols: Sequence[str],
    spec: BacktestJobSpec,
) -> tuple[RollBook, RollBook]:
    """Research protocol: align roll execution with actual raw 5m contract switches.

    Validated roll events use the exchange/TQ roll trading day (often a night
    session one trading day before the raw 5m continuous label switches).  Some
    events are 24-75h earlier than the first raw 5m bar with the new contract,
    which makes a new-contract position fill/close at the old contract's price
    (the "7 old-sample fake trades" and the SH 2024-12 anomaly).

    For the real-contract data phase (default-40 5m bars from 2024-10-25 on),
    build roll events directly from the actual 5m contract switch:
      ts = first bar of new contract
      old_contract/new_contract = raw labels
      old_price = last old-contract bar close; new_price = first new bar open
    Pseudo contracts (l8/l9) are ignored; l8-phase history is not used for the
    realistic window.  Returns (scoped_book, full_book_for_warmup).
    """
    start = spec.start_date or date(1970, 1, 1)
    end = spec.end_date or date(2100, 12, 31)
    prelook = start - timedelta(days=45)
    pre_start = datetime.combine(prelook, time.min)
    end_dt = datetime.combine(end + timedelta(days=1), time.min)
    full_events: dict[str, list[RollEvent]] = {}
    for symbol in symbols:
        try:
            bars = load_bars(symbol, "5m", start=pre_start, end=end_dt) or []
        except ValidationError:
            bars = []
        if len(bars) < 2:
            continue
        evs: list[RollEvent] = []
        for prev_bar, bar in zip(bars, bars[1:], strict=False):
            if bar.ts < pre_start or bar.ts > end_dt:
                continue
            if bar.ts <= pre_start:
                continue
            old_c = str(getattr(prev_bar, "contract", "") or "").lower()
            new_c = str(getattr(bar, "contract", "") or "").lower()
            if not old_c or not new_c or old_c == new_c:
                continue
            if not (_REAL_MONTH_CONTRACT_RE.match(old_c) and _REAL_MONTH_CONTRACT_RE.match(new_c)):
                continue
            evs.append(
                RollEvent(
                    symbol=symbol,
                    ts=bar.ts,
                    old_contract=old_c,
                    new_contract=new_c,
                    old_price=Decimal(str(prev_bar.close)),
                    new_price=Decimal(str(bar.open)),
                    source="raw_5m_switch",
                    verified=True,
                    validation="ok_raw_5m_switch",
                )
            )
        if evs:
            full_events[symbol] = evs
    full = RollBook(full_events, source_present=True)
    scoped: dict[str, list[RollEvent]] = {}
    for symbol, evs in full_events.items():
        sel = [e for e in evs if start <= trading_day_of(e.ts) <= end]
        if sel:
            scoped[symbol] = sel
    return RollBook(scoped, source_present=True), full


def _roll_cost_from_trades(trades: list[dict[str, Any]]) -> Decimal:
    """按换月 order_id（``ROLL-C-``/``ROLL-O-``）从成交流水汇总 roll_cost。

    这部分手续费已包含在 ``commission_total`` 中；报告把换月作为子项单列，
    不得重复计入或漏计（成本设计 §7）。无换月成交返回 0。
    """
    return sum(
        (
            Decimal(str(trade.get("commission", 0)))
            for trade in trades
            if str(trade.get("order_id", "")).startswith(ROLL_ORDER_ID_PREFIXES)
        ),
        Decimal("0"),
    )


def _run_strategy_job(
    run_id: str,
    spec: BacktestJobSpec,
    *,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None],
    cancel_check: Callable[[], bool],
) -> BacktestReport:
    """用户策略多周期回测（15m/60m 信号 + 1m 执行 + L7/L8 换月）。

    CODE 与 IR 共用成本口径：``cost_model`` 由父进程按 DB profile 冻结后
    经快照传入 bwrap；缺失时 BacktestBroker fail-closed，不用旧默认值。
    """
    code = str(spec.strategy_code)
    loaded = load_strategy(code)
    intervals = spec.signal_intervals or ("15m",)
    subscriptions = tuple((symbol, interval) for symbol in spec.symbols for interval in intervals)
    signal_bars: dict[tuple[str, int], list] = {}
    # 5m is both the execution interval and a signal/management interval for
    # S-05-like strategies. Load each (symbol, interval) once and share the raw
    # list; the engine shares the once-mapped raw list with execution bars.
    # This keeps 40-symbol 5m single-account research jobs inside the worker
    # memory budget without changing data semantics.
    raw_bars_cache: dict[tuple[str, str], list] = {}

    def _cached_range_bars(symbol: str, interval: str) -> list:
        key = (symbol, interval)
        cached = raw_bars_cache.get(key)
        if cached is None:
            label = (
                "执行数据"
                if interval == spec.execution_interval and interval not in {iv for _, iv in subscriptions}
                else "历史数据"
            )
            cached = _load_range_bars(symbol, interval, spec, data_label=label)
            raw_bars_cache[key] = cached
        return cached

    for symbol, interval in subscriptions:
        bars = _cached_range_bars(symbol, interval)
        signal_bars[(symbol, _interval_minutes(interval))] = bars
    execution_bars: dict[str, list] = {}
    for symbol in spec.symbols:
        execution_bars[symbol] = _cached_range_bars(symbol, spec.execution_interval)

    raw_5m_rolls = str(spec.params.get("roll_source", "") or "") == "raw_5m"
    warmup_aligned_book: RollBook | None = None
    if raw_5m_rolls:
        roll_book, warmup_aligned_book = _build_raw_5m_roll_books(spec.symbols, spec)
    else:
        roll_book = _load_scoped_roll_book(spec)
    try:
        contract_map = load_contract_map()
    except ValidationError:
        contract_map = None

    runtime = StrategyRuntime(
        instance_id=run_id,
        strategy_code=code,
        risk_limits=RiskLimits(
            daily_loss_limit_pct=spec.risk_daily_loss_limit_pct,
            slice_drawdown_limit_pct=spec.risk_slice_drawdown_limit_pct,
            portfolio_drawdown_limit_pct=spec.risk_portfolio_drawdown_limit_pct,
        ),
        params=spec.params,
        subscriptions=[{"symbol": symbol, "interval": interval} for symbol, interval in subscriptions],
        mode="BACKTEST",
        capital_slice=spec.initial_capital,
        slice_peak=spec.initial_capital,
        daily_pnl=Decimal("0"),
        state={},
        recovering=False,
        execution_interval_minutes=_interval_minutes(spec.execution_interval),
        cost_model=cost_model,
    )
    if spec.warmup_bars > 0:
        # 预热复权必须覆盖 start_date 前发生的换月；只作用于 preload bars，
        # 不进入引擎的 roll_book（引擎 roll 事件仍严格限定在回测区间内）。
        warmup_roll_book = (
            warmup_aligned_book
            if warmup_aligned_book is not None
            else RollBook.load_default(DATA_ROOT).within(None, spec.end_date)
        )
        warmup_map: dict[tuple[str, int], list[Bar]] = {}
        for symbol, interval in subscriptions:
            warmup = _load_warmup_bars(
                symbol,
                interval,
                spec,
                roll_book=warmup_roll_book,
                contract_map=contract_map,
            )
            if warmup:
                warmup_map[(symbol, _interval_minutes(interval))] = warmup
        if warmup_map:
            runtime.preload(warmup_map)
    engine = MultiPeriodBacktestEngine(
        runtime,
        signal_bars,
        execution_bars,
        roll_book=roll_book,
        contract_map=contract_map,
        roll_pause_bars=1,
        roll_adjust=spec.roll_adjust,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )
    result = engine.run()
    report = build_strategy_report(
        run_id=run_id,
        config=MultiPeriodBacktestConfig(
            strategy_name=spec.strategy_name or loaded.class_name,
            code_hash=loaded.code_hash,
            params=dict(spec.params),
            signal_intervals=tuple(intervals),
            execution_interval=spec.execution_interval,
            subscriptions=subscriptions,
            # B-5：报告口径必须跟随任务请求，不再硬编码 ratio。
            roll_adjust=spec.roll_adjust,
            warmup_bars=spec.warmup_bars,
            roll_events=tuple(
                {
                    # B-2：events_for 已把 event.symbol 绑定为回测实际 symbol
                    # （普通小写、CZCE 大写），报告直接复用，不再手工归一。
                    "symbol": event.symbol,
                    "ts": event.ts.isoformat(),
                    "old_contract": event.old_contract,
                    "new_contract": event.new_contract,
                    "old_price": str(event.old_price),
                    "new_price": str(event.new_price),
                    "source": event.source,
                    "verified": event.verified,
                    "validation": event.validation,
                    "mapping_override": event.mapping_override,
                }
                for symbol in spec.symbols
                for event in roll_book.events_for(symbol)
            ),
            **roll_book.stats(list(spec.symbols)),
            # R-11.12：换月三态需要区分“事件文件缺失”和“该品种无事件”。
            roll_source_present=roll_book.source_present,
            roll_has_symbols=any(roll_book.has_symbol(symbol) for symbol in spec.symbols),
        ),
        result=result,
        initial_capital=spec.initial_capital,
        risk_per_trade_pct=spec.risk_per_trade_pct,
    )
    if runtime.broker is not None:
        report.config["cost"] = runtime.broker.cost_summary(roll_cost=_roll_cost_from_trades(runtime.broker.trade_log))
    # B-02 P1：resting LIMIT 生命周期可观测性（未触价/TTL/撤单/换月撤单/成交）。
    report.config["resting"] = runtime.resting_stats
    return report


def run_sandboxed_strategy_job(run_id: str, raw: dict[str, Any]) -> BacktestReport:
    """在 bwrap 内跑用户策略回测；父进程负责进度/取消与落库。

    子进程只读挂载行情/合约数据，无 DB/Redis/CTP 凭证、无网络；回测报告
    通过 JSONL stdout 回传。主进程在此函数内更新 Redis progress，检测取消。
    """
    client = redis_sync.from_url(settings.redis_url, decode_responses=True)
    progress_key = _key("progress", run_id)
    cancel_key = _key("cancel", run_id)
    client.set(progress_key, 0, ex=_KEY_TTL)
    # data/ 只读挂载进沙箱；旧缓存 0600 会让沙箱 uid 读不到交易日历。
    ensure_cache_readable()
    limits = SandboxLimits(memory_mb=int(os.environ.get("ATS_BACKTEST_SANDBOX_MEMORY_MB", "6144")))
    argv = build_sandbox_command(
        worker_module="futures_trading.processes.backtest_sandbox_worker",
        data_dir=DATA_ROOT,
    )
    proc: subprocess.Popen[bytes] | None = None
    report_payload: dict[str, Any] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            preexec_fn=sandbox_preexec(limits),
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            (json.dumps({"run_id": run_id, "request": raw}, ensure_ascii=False, default=str) + "\n").encode()
        )
        proc.stdin.close()
        for line in proc.stdout:
            if client.exists(cancel_key):
                proc.terminate()
                raise BacktestCancelled("回测已取消")
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError(f"回测沙箱协议损坏：{line[:200]!r}") from exc
            kind = str(message.get("type", ""))
            if kind == "progress":
                client.set(progress_key, int(message.get("pct", 0)), ex=_KEY_TTL)
            elif kind == "error":
                raise ValidationError(f"回测沙箱失败：{message.get('error', '')}")
            elif kind == "report":
                value = message.get("report")
                if isinstance(value, dict):
                    report_payload = value
            elif kind == "universe_artifact":
                # auto CODE：沙箱只读挂载，逐日名单 artifact 由父进程原子落盘。
                value = message.get("payload")
                if isinstance(value, dict):
                    save_universe_timeline(run_id, value)
        code = proc.wait()
        if code != 0 or report_payload is None:
            raise ValidationError(f"回测沙箱未返回报告（exit={code}）")
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        client.close()

    created_at = _parse_ts(report_payload.get("created_at")) if report_payload.get("created_at") else None
    report = BacktestReport(
        run_id=run_id,
        config=dict(report_payload.get("config") or {}),
        metrics=dict(report_payload.get("metrics") or {}),
        equity_curve=list(report_payload.get("equity_curve") or []),
        trades=list(report_payload.get("trades") or []),
        signal_stats={str(k): int(v) for k, v in (report_payload.get("signal_stats") or {}).items()},
        signal_reject_reasons={str(k): int(v) for k, v in (report_payload.get("signal_reject_reasons") or {}).items()},
        created_at=created_at,
    )
    save_equity_curve(
        run_id,
        [
            (_parse_ts(point.get("ts"), datetime.now(UTC)), Decimal(str(point.get("equity", 0))))
            for point in report.equity_curve
        ],
    )
    return report


__all__ = [
    "BacktestJobSpec",
    "QUEUE_KEY",
    "claim_run",
    "create_run",
    "enqueue",
    "fail_run",
    "finish_run",
    "mark_cancelled",
    "read_progress",
    "recover_interrupted",
    "recover_pending_not_queued",
    "request_cancel",
    "build_job_cost_model",
    "run_job",
    "run_sandboxed_strategy_job",
]
