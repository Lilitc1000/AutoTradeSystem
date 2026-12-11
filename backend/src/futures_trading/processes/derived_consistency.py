"""派生周期一致性检查（maintenance 内容门禁与 repair_worker 清脏共用）。

职责边界：
- 定义派生行与 1m 聚合的交易日窗口比较：只比较窗口内**最后桶** OHLCV；
- 输出 ``ConsistencyReport``（numeric/lineage/skipped 分离），numeric 才是
  门禁 FAIL 依据，lineage 只提示血缘差异；
- 提供 dirty entry 的 late_ts 解析、交易日归属与 ``--replace-start`` 下界推导；
- 提供 build 前置整桶 1m 完整性门禁（``incomplete_last_minute``）：按
  ``bucket_final_at``/``expected_minutes`` 校验，4h 桶起点/中间缺根都不得放行；
- 不读写 Redis、不执行子进程：纯检查/派生逻辑，供 ``derived_repair`` 等复用。

交易日窗口口径：夜盘 21:00 起、凌晨 02:30 等左标签桶按与窗口重叠判断，
不用自然日 ``normalize()`` 截断；未知品种/非交易日/日历不可用 fail-closed
记为 skipped，由调用方决定保留 dirty。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from typing import Any

import pandas as pd

from futures_trading.common.instrument_registry import NO_SOURCE_SYMBOLS
from futures_trading.common.trading_calendar import TradingCalendarError, trading_day_of
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    bucket_final_at,
    bucket_start,
    day_window,
    expected_minutes,
    interval_name,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    latest_ts,
    load_bars_df,
    load_bars_range,
)

logger = logging.getLogger("derived_consistency")

# build_intervals 产出的全部分钟周期（day 由 backfill 提供，不在此列）。
DERIVED_INTERVALS: dict[str, int] = {
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
}
# build/一致性实际校验的桶周期（去重，供整桶 1m 完整性检查枚举）。
DERIVED_MINUTE_SIZES: tuple[int, ...] = tuple(DERIVED_INTERVALS.values())
# 派生内容一致性容差：价格按最小变动单位留 0.01；成交量按累加误差收敛。
DERIVED_CONSISTENCY_PRICE_TOLERANCE = 0.01
DERIVED_CONSISTENCY_VOLUME_TOLERANCE = 1e-6


@dataclass(frozen=True)
class ConsistencyIssue:
    """一条一致性/血缘/跳过记录（结构化落盘，日志只打印 message）。"""

    symbol: str
    interval: str
    bucket: str
    kind: str
    message: str
    field: str = ""
    derived_lineage: tuple[str, str, str] | None = None
    minute_lineages: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class ConsistencyReport:
    """按交易日窗口检查的一致性报告。

    ``numeric`` 才是门禁 FAIL 依据（OHLCV 数值/完整性/无对照数据）；
    ``lineage`` 只表示派生行与 1m 桶血缘不同（如历史 L8 legacy vs 具体
    合约 tq），不得计入 numeric；``skipped`` 是无法检查的品种/周期。
    """

    day: date
    numeric: tuple[ConsistencyIssue, ...] = ()
    lineage: tuple[ConsistencyIssue, ...] = ()
    skipped: tuple[ConsistencyIssue, ...] = ()

    @property
    def numeric_messages(self) -> list[str]:
        """只含 numeric 问题的文本列表（供只关心数值/完整性的调用方）。"""
        return [issue.message for issue in self.numeric]

    @property
    def ok(self) -> bool:
        """数值/完整性是否全部通过（血缘不参与）。"""
        return not self.numeric

    @property
    def blocking_skipped(self) -> tuple[ConsistencyIssue, ...]:
        """无法检查且**不得据此清 dirty** 的 skipped。

        ``NO_SOURCE`` 品种没有行情源，本不该有 dirty（历史遗留也应清掉），
        作为显式白名单排除；其余 skipped（无交易日窗口/日历不可用/1m 无数据）
        意味着修复结果未被验证，必须保留 dirty（INV-D-6 fail-closed）。
        """
        return tuple(
            issue
            for issue in self.skipped
            if issue.symbol.upper() not in NO_SOURCE_SYMBOLS
        )

    @property
    def clear_blocking_messages(self) -> list[str]:
        """清 dirty 门禁文本：numeric 问题 + 非白名单 skipped（任一即保留）。"""
        return [
            issue.message for issue in (*self.numeric, *self.blocking_skipped)
        ]

    def to_dict(self) -> dict[str, Any]:
        """完整报告（不可截断；maintenance 落盘使用）。"""
        return {
            "day": self.day.isoformat(),
            "numeric_count": len(self.numeric),
            "lineage_count": len(self.lineage),
            "skipped_count": len(self.skipped),
            "blocking_skipped_count": len(self.blocking_skipped),
            "numeric": [issue.__dict__ for issue in self.numeric],
            "lineage": [issue.__dict__ for issue in self.lineage],
            "skipped": [issue.__dict__ for issue in self.skipped],
        }


def _text(value: object) -> str:
    """血缘字段归一：None/NaN/空串 → 空串，其余小写去空白。"""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip().lower()


def _lineage_columns(columns: Iterable[str]) -> tuple[str, ...]:
    """DataFrame 可用的血缘列；三者全缺视为“无血缘信息”（旧测试文件）。"""
    available = {str(column) for column in columns}
    if not available.intersection({"contract", "series", "source"}):
        return ()
    return tuple(column for column in ("contract", "series", "source") if column in available)


def _row_lineage(row: pd.Series, columns: Iterable[str]) -> tuple[str, str, str] | None:
    """取一行的 ``(contract, series, source)``；无血缘列返回 None（不做血缘比较）。"""
    lineage_columns = _lineage_columns(columns)
    if not lineage_columns:
        return None
    contract = _text(row.get("contract")) if "contract" in lineage_columns else ""
    series = _text(row.get("series")) if "series" in lineage_columns else ""
    # 旧文件/缺列 source 按 legacy 读（与 parquet_store.normalize_bar_source 同口径）；
    # 派生 source=tq 时仍会正确报 lineage mismatch。
    source = (
        _text(row.get("source")) if "source" in lineage_columns else ""
    ) or "legacy"
    return contract, series, source


def _trading_day_window(
    symbol: str, day: date
) -> tuple[datetime, datetime] | None:
    """交易日窗口 [start, end)；未知品种/非交易日/日历不可用返回 None。"""
    try:
        return day_window(symbol, datetime.combine(day, time_of_day.min))
    except TradingCalendarError as exc:
        logger.warning("%s: 一致性检查交易日历不可用（跳过）：%s", symbol, exc)
        return None


def _symbol_consistency_report(
    symbol: str,
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None],
) -> tuple[list[ConsistencyIssue], list[ConsistencyIssue], list[ConsistencyIssue]]:
    """单品种按交易日窗口检查最后桶 OHLCV 与 1m 聚合。

    只比较窗口内**最后桶**；派生行按桶与窗口重叠（左标签 4h 桶 20:00 属于
    21:00 起的夜盘）；同血缘才做 numeric，跨血缘只记 lineage；桶内 1m 不完整
    计 numeric FAIL。函数内不打印，由 gate/worker 决定日志截断。
    """
    numeric: list[ConsistencyIssue] = []
    lineage: list[ConsistencyIssue] = []
    skipped: list[ConsistencyIssue] = []
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        skipped.append(
            ConsistencyIssue(symbol, "*", "", "skipped", f"{symbol}: NO_SOURCE 品种跳过")
        )
        return numeric, lineage, skipped
    window_bounds = _trading_day_window(symbol, day)
    if window_bounds is None:
        skipped.append(
            ConsistencyIssue(
                symbol,
                "*",
                "",
                "skipped",
                f"{symbol}: 无交易日窗口（未知品种/非交易日/日历不可用），跳过一致性检查",
            )
        )
        return numeric, lineage, skipped
    start, end = window_bounds
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)

    df1 = loader(symbol, "1m")
    if df1 is None or df1.empty or "ts" not in df1.columns:
        skipped.append(
            ConsistencyIssue(symbol, "1m", "", "skipped", f"{symbol}: 1m 无数据，跳过")
        )
        return numeric, lineage, skipped
    ts1 = pd.to_datetime(df1["ts"])
    one_mask = (ts1 >= start_ts) & (ts1 < end_ts)
    if not bool(one_mask.any()):
        skipped.append(
            ConsistencyIssue(
                symbol,
                "1m",
                "",
                "skipped",
                f"{symbol}: 交易日 {day} 窗口内无 1m 数据，跳过",
            )
        )
        return numeric, lineage, skipped
    one_window = df1.loc[one_mask].copy()
    one_window["ts"] = ts1[one_mask].to_numpy()
    one_window = one_window.sort_values("ts", kind="stable")
    one_lineage_columns = _lineage_columns(one_window.columns)

    for interval, minutes in DERIVED_INTERVALS.items():
        frame = loader(symbol, interval)
        if frame is None or frame.empty or "ts" not in frame.columns:
            continue
        interval_ts = pd.to_datetime(frame["ts"])
        # 左标签桶可能早于窗口起点（4h 20:00 → 夜盘 21:00）：按桶与窗口
        # 有重叠筛选，不能用 ts 是否落在窗口内截断。
        mask = (interval_ts < end_ts) & (
            interval_ts + pd.Timedelta(minutes=minutes) > start_ts
        )
        if not bool(mask.any()):
            continue
        rows = frame.loc[mask].copy()
        rows["ts"] = interval_ts[mask].to_numpy()
        rows = rows.sort_values("ts", kind="stable")
        last = rows.iloc[-1]
        bucket = pd.Timestamp(last["ts"]).floor(f"{minutes}min")
        bucket_end = min(bucket + pd.Timedelta(minutes=minutes), end_ts)
        bucket_rows = one_window[
            (one_window["ts"] >= bucket) & (one_window["ts"] < bucket_end)
        ]
        bucket_label = f"{bucket:%Y-%m-%d %H:%M}"
        if bucket_rows.empty:
            message = (
                f"{symbol}: {interval} 当日最后桶 {bucket:%H:%M} 无对应 1m 数据"
            )
            numeric.append(
                ConsistencyIssue(
                    symbol, interval, bucket_label, "numeric", message, field="1m"
                )
            )
            continue

        derived_lineage = _row_lineage(last, rows.columns)
        minute_lineages = sorted(
            {
                item
                for _, row in bucket_rows.iterrows()
                for item in [_row_lineage(row, one_lineage_columns)]
                if item is not None
            }
        )
        if derived_lineage is not None and minute_lineages and set(minute_lineages) != {
            derived_lineage
        }:
            message = (
                f"{symbol}: {interval} 最后桶 {bucket:%H:%M} 血缘不一致"
                f"（派生={derived_lineage} 1m={minute_lineages}）；"
                "不参与 numeric 比较"
            )
            lineage.append(
                ConsistencyIssue(
                    symbol,
                    interval,
                    bucket_label,
                    "lineage",
                    message,
                    field="lineage",
                    derived_lineage=derived_lineage,
                    minute_lineages=tuple(minute_lineages),
                )
            )
            continue

        expected_minutes_set = expected_minutes(
            symbol,
            max(bucket.to_pydatetime(), start),
            bucket_end.to_pydatetime(),
        )
        actual_minutes = {
            stamp.to_pydatetime()
            for stamp in pd.to_datetime(bucket_rows["ts"]).dropna()
        }
        missing = sorted(expected_minutes_set - actual_minutes)
        if missing:
            message = (
                f"{symbol}: {interval} 最后桶 {bucket:%H:%M} 桶内 1m 不完整"
                f" 缺 {len(missing)} 根（首个 {missing[0]:%H:%M}）"
            )
            numeric.append(
                ConsistencyIssue(
                    symbol, interval, bucket_label, "numeric", message, field="complete"
                )
            )
            continue

        expected_values = {
            "open": float(bucket_rows.iloc[0]["open"]),
            "high": float(bucket_rows["high"].max()),
            "low": float(bucket_rows["low"].min()),
            "close": float(bucket_rows.iloc[-1]["close"]),
            "volume": float(bucket_rows["volume"].sum()),
        }
        for field_name, expected_value in expected_values.items():
            if field_name not in rows.columns:
                message = f"{symbol}: {interval} 当日最后桶缺 {field_name} 列"
                numeric.append(
                    ConsistencyIssue(
                        symbol, interval, bucket_label, "numeric", message, field=field_name
                    )
                )
                continue
            actual_raw = last[field_name]
            if pd.isna(actual_raw) or pd.isna(expected_value):
                message = (
                    f"{symbol}: {interval} 最后桶 {bucket:%H:%M} {field_name} 为空"
                    "（派生或 1m 聚合缺值）"
                )
                numeric.append(
                    ConsistencyIssue(
                        symbol, interval, bucket_label, "numeric", message, field=field_name
                    )
                )
                continue
            actual = float(actual_raw)
            tolerance = (
                DERIVED_CONSISTENCY_VOLUME_TOLERANCE
                if field_name == "volume"
                else DERIVED_CONSISTENCY_PRICE_TOLERANCE
            )
            if abs(actual - expected_value) > tolerance + 1e-9:
                message = (
                    f"{symbol}: {interval} 最后桶 {bucket:%H:%M} {field_name} 不一致"
                    f"（派生={actual:.4f} 1m={expected_value:.4f} 容差={tolerance}）"
                )
                numeric.append(
                    ConsistencyIssue(
                        symbol,
                        interval,
                        bucket_label,
                        "numeric",
                        message,
                        field=field_name,
                    )
                )
    return numeric, lineage, skipped


def consistency_report(
    symbols: Iterable[str],
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> ConsistencyReport:
    """全部给定品种的交易日窗口一致性报告（结构化，numeric 才是 FAIL）。"""
    numeric: list[ConsistencyIssue] = []
    lineage: list[ConsistencyIssue] = []
    skipped: list[ConsistencyIssue] = []
    for symbol in symbols:
        try:
            symbol_numeric, symbol_lineage, symbol_skipped = _symbol_consistency_report(
                symbol, day, loader
            )
        except Exception as exc:  # noqa: BLE001 - 单品种坏文件不能拖垮整轮检查
            symbol_numeric = [
                ConsistencyIssue(
                    symbol,
                    "*",
                    "",
                    "numeric",
                    f"{symbol}: 派生内容一致性检查异常 {exc}",
                )
            ]
            symbol_lineage, symbol_skipped = [], []
        numeric.extend(symbol_numeric)
        lineage.extend(symbol_lineage)
        skipped.extend(symbol_skipped)
    return ConsistencyReport(
        day=day,
        numeric=tuple(numeric),
        lineage=tuple(lineage),
        skipped=tuple(skipped),
    )


def consistency_issues(
    symbols: Iterable[str],
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """numeric 问题列表（血缘 mismatch 不计入；需要完整报告用 ``consistency_report``）。"""
    return consistency_report(symbols, day, loader=loader).numeric_messages


def consistency_ok(
    symbols: Iterable[str],
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> bool:
    """指定日最后桶 numeric 是否全部一致；检查异常按 fail-closed 返回 False。"""
    try:
        return consistency_report(symbols, day, loader=loader).ok
    except Exception as exc:  # noqa: BLE001 - 检查本身异常也必须 fail-closed
        logger.error("consistency=FAIL 检查异常：%s", exc)
        return False


def parse_late_moment(entry: Mapping[str, Any]) -> datetime | None:
    """解析 entry 的 late_ts（naive 本地时间）；缺失/损坏返回 None。"""
    raw = entry.get("late_ts")
    if isinstance(raw, datetime):
        return raw
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def parse_late_day(entry: Mapping[str, Any]) -> date | None:
    """解析 entry 的 late_ts 所属自然日；缺失/损坏返回 None。"""
    parsed = parse_late_moment(entry)
    return parsed.date() if parsed is not None else None


def _late_trading_day(moment: datetime) -> date:
    """late_ts 所属交易日；日历不可用时回退自然日（仅记录/检查，不猜数据）。"""
    try:
        return trading_day_of(moment)
    except TradingCalendarError as exc:
        logger.warning("late_ts=%s 交易日历不可用，回退自然日：%s", moment, exc)
        return moment.date()


def entry_days(entries: Iterable[Mapping[str, Any]]) -> list[date]:
    """需要做一致性检查的**交易日**：只取 dirty entry 的 late_ts 所属交易日。

    不再无条件包含今天：当天没有 dirty entry 就不检查当天，否则日盘当天
    尚无 1m 时会 skipped，导致 dirty 永远无法清理（2026-12-11 卡死事故）。
    无 entry 或 late_ts 全部损坏时返回空列表。
    """
    days: set[date] = set()
    for entry in entries:
        parsed = parse_late_moment(entry)
        if parsed is not None:
            days.add(_late_trading_day(parsed))
    return sorted(days)


def _bucket_completeness_reason(
    symbol: str,
    minutes: int,
    bucket: datetime,
    *,
    range_loader: Callable[[str, str, datetime, datetime], pd.DataFrame | None],
    now: datetime,
) -> str | None:
    """已定稿桶内应有 1m 是否齐全；缺任一分钟返回原因。

    ``bucket_final_at`` 同时承担两件事：判断桶是否属于真实交易段（4h 自然
    桶起点 20:00/12:00 不在 session 内，仍可能是有效桶），以及桶的定稿时刻。
    未定稿桶 build 的末桶守卫不会产出，这里不阻断；已定稿桶按
    ``expected_minutes`` 整桶校验，不能只看末一分钟（中间缺根同样会让
    build/一致性判不完整）。
    """
    final_at = bucket_final_at(symbol, bucket, minutes)
    if final_at is None or final_at > now:
        return None
    expected = expected_minutes(symbol, bucket, bucket + timedelta(minutes=minutes))
    if not expected:
        return None
    first = min(expected)
    end = max(expected) + timedelta(minutes=1)
    frame = range_loader(symbol, "1m", first, end)
    if frame is None or frame.empty or "ts" not in frame.columns:
        return (
            f"{interval_name(minutes)} 桶 {bucket:%m-%d %H:%M} "
            f"缺 {len(expected)} 根 1m（窗口内无 1m 数据）"
        )
    actual = {
        stamp.to_pydatetime()
        for stamp in pd.to_datetime(frame["ts"]).dropna()
    }
    missing = sorted(expected - actual)
    if not missing:
        return None
    return (
        f"{interval_name(minutes)} 桶 {bucket:%m-%d %H:%M} "
        f"缺 {len(missing)} 根 1m（首个 {missing[0]:%H:%M}）"
    )


def incomplete_last_minute(
    symbol: str,
    entries: Iterable[Mapping[str, Any]] = (),
    *,
    latest_loader: Callable[[str, str], datetime | None] = latest_ts,
    range_loader: Callable[
        [str, str, datetime, datetime], pd.DataFrame | None
    ] = load_bars_range,
    now: datetime | None = None,
) -> str | None:
    """dirty 影响桶的 1m 是否齐全；缺根返回原因（build 前置门禁）。

    修复前置门禁：1m 缺任一分钟时 build 的末桶守卫会剔除不完整桶（或保留
    既有脏行），随后一致性检查必然 numeric FAIL、dirty 保留、下一轮又整批
    重建——同一输入无限循环。这里在 build 前按**整桶**校验：

    1. 每条 dirty entry 的 ``late_interval`` 是派生周期时，检查包含
       ``late_ts`` 的该周期桶（4h 自然桶起点 20:00/12:00 不在 session 内
       也必须检查，不能要求 ``late_ts ∈ session``）；
    2. 每条 entry 所属交易日的窗口最后桶（每个派生周期各一个）：
       build 的末桶守卫与一致性检查都作用于最后桶，必须与 entry 桶一起
       校验；历史夜盘 dirty 也不能因为“最新段完整”被误放行；
    3. 桶内 ``expected_minutes``（精确 session 裁剪）必须全部存在；只有
       已定稿桶（``bucket_final_at <= now``）才检查，未定稿桶 build 不会
       产出，不阻断。

    缺根时不 build、保留 dirty，等 backfill/实时补写后自动恢复，不伪造
    缺失分钟。``NO_SOURCE`` 品种没有行情源、本不该有 1m：与一致性白名单
    同口径直接返回 None；无 entry 时退回检查 1m 最新 ts 所属桶。未知品种
    无 session 表，``bucket_final_at`` 返回 None，整体不被阻断。
    """
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        return None
    current = now or datetime.now()
    parsed: list[tuple[int | None, datetime]] = []
    for entry in entries:
        moment = parse_late_moment(entry)
        if moment is None:
            continue
        interval = str(entry.get("late_interval") or "").strip()
        parsed.append((DERIVED_INTERVALS.get(interval), moment))
    if not parsed:
        latest = latest_loader(symbol, "1m")
        if latest is None:
            return "1m 无数据，无法确认最后桶"
        parsed = [(None, latest)]

    targets: set[tuple[int, datetime]] = set()
    affected_days: set[date] = set()
    for minutes, moment in parsed:
        if minutes is not None:
            targets.add((minutes, bucket_start(moment, minutes)))
        else:
            # 1m 补写会重建所属交易日全部派生桶：按每个周期检查包含它的桶。
            for size in DERIVED_MINUTE_SIZES:
                targets.add((size, bucket_start(moment, size)))
        affected_days.add(_late_trading_day(moment))
    for affected_day in sorted(affected_days):
        window = _trading_day_window(symbol, affected_day)
        if window is None:
            continue
        last_minute = window[1] - timedelta(minutes=1)
        for size in DERIVED_MINUTE_SIZES:
            targets.add((size, bucket_start(last_minute, size)))

    try:
        for minutes, bucket in sorted(targets, key=lambda item: (item[1], item[0])):
            reason = _bucket_completeness_reason(
                symbol,
                minutes,
                bucket,
                range_loader=range_loader,
                now=current,
            )
            if reason:
                return reason
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        # 检查失败按不完整处理：在无法确认 1m 完整时不得重建（fail-closed）。
        logger.warning(
            "%s: 检查最后 1m 桶失败（按不完整延后）：%s", symbol, str(exc)[:120]
        )
        return "最后 1m 桶检查失败"
    return None


def dirty_start_days(entries: Iterable[Mapping[str, Any]]) -> dict[str, date]:
    """按 symbol 汇总 dirty entry 的最早 ``--replace-start`` 日期。

    - 日盘迟到（>=08:00）：自然日即覆盖范围下界；
    - 凌晨迟到（00:00–08:00，属前一自然日 21:00 开始的交易日窗口）：必须
      回退到该交易日窗口起点日期，否则 ``--replace-start`` 会漏掉前夜盘桶；
    - 缺失/损坏的条目忽略。

    ``repair_symbols`` 用该日期作为 ``--replace-start`` 的下界：只有迟到
    1m 影响范围内的派生行才允许被 1m 聚合覆盖，更早的健康历史原样保留。
    """
    days: dict[str, date] = {}
    for entry in entries:
        symbol = str(entry.get("symbol") or "").strip()
        moment = parse_late_moment(entry)
        if not symbol or moment is None:
            continue
        start_day = moment.date()
        if moment.time() < time_of_day(8, 0):
            trading_day = _late_trading_day(moment)
            window = _trading_day_window(symbol, trading_day)
            start_day = (
                window[0].date() if window is not None else trading_day
            )
        current = days.get(symbol)
        if current is None or start_day < current:
            days[symbol] = start_day
    return days
