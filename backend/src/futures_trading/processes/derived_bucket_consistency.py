"""dirty entry 受影响桶一致性校验（repair_worker 前置只读门禁）。

与 ``derived_consistency.consistency_report`` 的分工：
- ``consistency_report`` 只比较交易日窗口**最后桶**，用于 maintenance/修复后门禁；
- 本模块按每条 dirty entry 的 ``late_ts`` 展开它影响的**全部已定稿桶**
  （1m entry → 3m/5m/15m/30m/60m/4h；派生周期 entry → 该周期桶），
  用 1m 按 ``aggregate_bucket``/``expected_minutes`` 口径重算并逐字段比较。
  10:14 这类非最后桶不会被“最后桶一致”掩盖。
- 可选 ``allowed_intervals`` 供只关心部分周期的调用方（策略启动新鲜度门禁）
  裁剪校验范围：1m entry 只展开允许的派生周期，其它派生 entry 只在自身
  属于允许集合时校验；不传时保持全周期（repair_worker 默认行为不变）。

边界：只读、不写 Redis、不 build。1m 缺根/派生行缺失/派生列缺失/数值
不一致返回具体原因；未定稿桶返回原因而不是当作一致（调用方不得据此清 dirty）。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd

from futures_trading.common.instrument_registry import NO_SOURCE_SYMBOLS
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.processes.derived_consistency import (
    DERIVED_CONSISTENCY_PRICE_TOLERANCE,
    DERIVED_CONSISTENCY_VOLUME_TOLERANCE,
    DERIVED_INTERVALS,
    DERIVED_MINUTE_SIZES,
    parse_late_moment,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    aggregate_bucket,
    bucket_final_at,
    bucket_start,
    expected_minutes,
    interval_name,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_LEGACY,
    BAR_SOURCE_TICK,
    load_bars_df,
    load_bars_range,
    normalize_bar_source,
)
from futures_trading.trading.infrastructure.trading_sessions import static_sessions


def _aggregate_1m_bucket(
    symbol: str,
    minutes: int,
    bucket: datetime,
    *,
    range_loader: Callable[[str, str, datetime, datetime], pd.DataFrame | None],
) -> tuple[Bar | None, str | None]:
    """按 ``aggregate_bucket`` 口径从 1m 聚合指定桶；返回 (bar, 原因)。

    ``expected_minutes`` 决定桶内应有 1m；缺根/缺列/聚合异常都返回原因，
    不返回伪造 bar。非交易桶（expected 为空）返回 (None, None)，由调用方跳过。
    """
    expected = expected_minutes(symbol, bucket, bucket + timedelta(minutes=minutes))
    if not expected:
        return None, None
    interval = interval_name(minutes)
    first = min(expected)
    end = max(expected) + timedelta(minutes=1)
    frame = range_loader(symbol, "1m", first, end)
    if frame is None or frame.empty or "ts" not in frame.columns:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 缺 {len(expected)} 根 1m（窗口内无 1m 数据）"
    actual = {stamp.to_pydatetime() for stamp in pd.to_datetime(frame["ts"]).dropna()}
    missing = sorted(expected - actual)
    if missing:
        return None, (
            f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 缺 {len(missing)} 根 1m（首个 {missing[0]:%H:%M}）"
        )
    required = ("open", "high", "low", "close", "volume")
    missing_columns = [name for name in required if name not in frame.columns]
    if missing_columns:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 1m 缺 {','.join(missing_columns)} 列"
    ts_values = pd.to_datetime(frame["ts"])
    mask = ts_values.isin(expected)
    rows = frame.loc[mask].copy()
    rows["ts"] = ts_values[mask].to_numpy()
    rows = rows.sort_values("ts", kind="stable")
    # 1m NaN 不能参与聚合后当一致：Decimal("NaN") 与派生行比较时
    # ``abs(actual - NaN) > tolerance`` 恒为 False，会误判为一致（P0）。
    if rows[list(required)].isna().any().any():
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 1m 含空值（NaN），无法确认一致"
    try:
        bars = [
            Bar(
                symbol=symbol,
                interval_minutes=1,
                ts=pd.Timestamp(row["ts"]).to_pydatetime(),
                open=Price(Decimal(str(row["open"]))),
                high=Price(Decimal(str(row["high"]))),
                low=Price(Decimal(str(row["low"]))),
                close=Price(Decimal(str(row["close"]))),
                volume=Quantity(Decimal(str(row["volume"]))),
                open_interest=(
                    Quantity(Decimal(str(row["open_interest"]))) if "open_interest" in rows.columns else Quantity(ZERO)
                ),
            )
            for _, row in rows.iterrows()
        ]
        aggregated = aggregate_bucket(bars, minutes, final=True, bucket_ts=bucket)
    except (TypeError, ValueError, KeyError, InvalidOperation) as exc:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 1m 聚合失败：{str(exc)[:120]}"
    if aggregated is None:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 1m 聚合为空"
    return aggregated, None


def _derived_bucket_row(
    symbol: str,
    minutes: int,
    bucket: datetime,
    *,
    loader: Callable[[str, str], pd.DataFrame | None],
) -> tuple[pd.Series | None, str | None]:
    """读取派生周期桶行；文件/行/列缺失返回原因（fail-closed）。"""
    interval = interval_name(minutes)
    frame = loader(symbol, interval)
    if frame is None or frame.empty or "ts" not in frame.columns:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行缺失（无数据）"
    missing_columns = [name for name in ("open", "high", "low", "close", "volume") if name not in frame.columns]
    if missing_columns:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行缺 {','.join(missing_columns)} 列"
    ts_values = pd.to_datetime(frame["ts"])
    rows = frame.loc[ts_values == pd.Timestamp(bucket)]
    if rows.empty:
        return None, f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行缺失"
    return rows.iloc[-1], None


def _derived_source_issue(
    symbol: str,
    minutes: int,
    bucket: datetime,
    row: pd.Series,
) -> str | None:
    """派生行 source 是否证明“已非 provisional”，否则返回需重建原因。

    值相同不代表可清 dirty：TQ final 覆盖 tick 末根时磁盘派生行可能仍是
    ``source=tick``（provisional 终态），或缺少 source 列/值为
    ``legacy``，都无法证明该行已被定稿来源重建。只有 ``tq``/``ctp``/``tdx``
    这类明确非 tick 来源才允许 compare-delete（INV-DIRTY-09）。
    """
    interval = interval_name(minutes)
    if "source" not in row.index:
        return f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行缺 source 列（无法确认非 tick），需重建"
    source = normalize_bar_source(row.get("source"))
    if source == BAR_SOURCE_TICK:
        return f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行 source=tick（provisional 终态），需重建"
    if source == BAR_SOURCE_LEGACY:
        return f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 派生行 source=legacy（无法确认非 tick），需重建"
    return None


def entries_consistency_issues(
    symbol: str,
    entries: Iterable[Mapping[str, Any]],
    *,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
    range_loader: Callable[[str, str, datetime, datetime], pd.DataFrame | None] = load_bars_range,
    now: datetime | None = None,
    allowed_intervals: Collection[str] | None = None,
) -> list[str]:
    """校验 dirty entry 影响的**全部已定稿桶**，返回不一致原因（空 = 已一致）。

    这是 repair_worker 的前置只读检查，不能由只查最后桶的
    ``consistency_report`` 替代（10:14 这类非最后桶会被漏掉）：

    - ``late_interval="1m"``：检查所有派生周期中包含 ``late_ts`` 的桶；
      传入 ``allowed_intervals`` 时只检查其中属于派生周期的目标；
    - ``late_interval=派生周期``：只检查该周期包含 ``late_ts`` 的桶；
      不在 ``allowed_intervals`` 内时忽略该 entry；
    - ``allowed_intervals`` 裁剪后没有任何需校验派生桶时返回空列表（表示
      调用方关心的周期未受影响）；未传时仍保留“无可校验 target” fail-closed；
      ``allowed_intervals`` 必须是周期名集合，误传 ``str`` 直接抛 ``TypeError``；
    - 只比较 ``bucket_final_at <= now`` 的已定稿桶；未定稿桶返回原因而不是
      当作一致（调用方不得据此清 dirty，也不应为它 build）；
    - 1m 缺根/派生行缺失/派生列缺失/OHLCV 不一致均返回具体原因。

    函数只读、不写 Redis、不 build；读取/解析异常向上抛，由调用方按
    fail-closed 处理（保留 dirty、记录 CHECK_FAILED）。

    未知品种/无 session 或本轮实际未校验任何 target 时返回“无法校验”原因，
    不能把空列表当一致（P0：bucket_final_at 全为 None 时曾被误清 dirty）。
    """
    if isinstance(allowed_intervals, str):
        # str 也是 Collection[str]，误传 "5m" 会被拆成 {'5', 'm'} 导致
        # allowed 集合为空/失真并 fail-open，入口显式拒绝。
        raise TypeError("allowed_intervals 必须是周期名集合（如 {'1m', '5m'}），不能传单个字符串")
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        return []
    # 先确认品种有交易时段：未知品种的 bucket_final_at 全部返回 None，
    # 若直接遍历会得到空 issues，被调用方误判为“已一致”而清 dirty。
    if not static_sessions(symbol):
        return [f"{symbol}: 未知品种或无交易时段（无法校验受影响桶），保留待重试"]
    current = now or datetime.now()
    issues: list[str] = []
    targets: set[tuple[int, datetime]] = set()
    allowed_set: set[str] | None = None
    allowed_sizes: tuple[int, ...] | None = None
    if allowed_intervals is not None:
        allowed_set = {str(value or "").strip() for value in allowed_intervals}
        allowed_sizes = tuple(minutes for minutes in DERIVED_MINUTE_SIZES if interval_name(minutes) in allowed_set)
    for entry in entries:
        moment = parse_late_moment(entry)
        interval = str(entry.get("late_interval") or "").strip()
        if moment is None:
            issues.append(f"{symbol}: dirty entry 缺少有效 late_ts（{entry.get('late_ts')!r}），无法校验受影响桶")
            continue
        if interval == "1m":
            if allowed_sizes is not None:
                if not allowed_sizes:
                    # 调用方只关心 1m 本身：1m 原始序列无派生桶可校验。
                    continue
                sizes = allowed_sizes
            else:
                sizes = DERIVED_MINUTE_SIZES
        elif interval in DERIVED_INTERVALS:
            if allowed_set is not None and interval not in allowed_set:
                continue
            sizes = (DERIVED_INTERVALS[interval],)
        else:
            issues.append(f"{symbol}: dirty entry late_interval={interval!r} 不支持受影响桶校验")
            continue
        for size in sizes:
            targets.add((size, bucket_start(moment, size)))

    # 同一 symbol 的多个 target 会反复读取同一派生文件：按 (symbol, interval)
    # 缓存 loader 结果，避免每轮数百次全量读（P2）。
    frame_cache: dict[tuple[str, str], pd.DataFrame | None] = {}

    def cached_loader(target_symbol: str, interval: str) -> pd.DataFrame | None:
        key = (target_symbol, interval)
        if key not in frame_cache:
            frame_cache[key] = loader(target_symbol, interval)
        return frame_cache[key]

    validated = 0
    for minutes, bucket in sorted(targets, key=lambda item: (item[1], item[0])):
        interval = interval_name(minutes)
        final_at = bucket_final_at(symbol, bucket, minutes)
        if final_at is None:
            # 非交易桶（午休/无 session）：build 不会产出，也不需要校验。
            continue
        if final_at > current:
            issues.append(
                f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} 未定稿"
                f"（final_at={final_at:%m-%d %H:%M}），等待定稿后再校验"
            )
            continue
        aggregated, reason = _aggregate_1m_bucket(symbol, minutes, bucket, range_loader=range_loader)
        if reason is not None:
            issues.append(reason)
            continue
        if aggregated is None:
            continue
        row, reason = _derived_bucket_row(symbol, minutes, bucket, loader=cached_loader)
        if reason is not None:
            issues.append(reason)
            continue
        if row is None:
            continue
        validated += 1
        expected_values = {
            "open": float(aggregated.open),
            "high": float(aggregated.high),
            "low": float(aggregated.low),
            "close": float(aggregated.close),
            "volume": float(aggregated.volume),
        }
        bucket_issues: list[str] = []
        for field_name, expected_value in expected_values.items():
            if pd.isna(expected_value):
                # 1m 聚合值 NaN 不能当一致：NaN 与任何数值比较都为 False。
                bucket_issues.append(f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} {field_name} 1m 聚合值为空（NaN）")
                continue
            raw = row[field_name]
            if pd.isna(raw):
                bucket_issues.append(
                    f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} {field_name} 为空（派生或 1m 聚合缺值）"
                )
                continue
            actual = float(raw)
            tolerance = (
                DERIVED_CONSISTENCY_VOLUME_TOLERANCE if field_name == "volume" else DERIVED_CONSISTENCY_PRICE_TOLERANCE
            )
            if abs(actual - expected_value) > tolerance + 1e-9:
                bucket_issues.append(
                    f"{symbol}: {interval} 桶 {bucket:%m-%d %H:%M} {field_name} 不一致"
                    f"（派生={actual:.4f} 1m={expected_value:.4f} 容差={tolerance}）"
                )
        # 值一致仍要看来源：source=tick/legacy/缺失不能证明已定稿重建。
        if not bucket_issues:
            source_issue = _derived_source_issue(symbol, minutes, bucket, row)
            if source_issue is not None:
                bucket_issues.append(source_issue)
        issues.extend(bucket_issues)
    if validated == 0 and not issues:
        if allowed_intervals is not None and not targets:
            # 全部 entry 都被 allowed_intervals 裁剪（或无允许派生目标），
            # 属于调用方有意缩小范围：没有需要校验的桶，视为通过。
            return []
        # 所有 target 都无交易时段（bucket_final_at=None）或 entries 为空：
        # 空 issues 会被调用方当“已一致”，必须显式返回无法校验原因。
        issues.append(f"{symbol}: 无可校验的受影响桶（实际校验 target=0），无法确认一致，保留待重试")
    # 同一桶被多条 entry 命中时只保留一次原因，避免日志重复。
    return list(dict.fromkeys(issues))
