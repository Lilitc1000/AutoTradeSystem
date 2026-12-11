#!/usr/bin/env python3
"""从 1m 本地生成全部分钟级页面周期（3m/5m/15m/30m/60m/4h）——仅需拉 1m+day。

原理：全部周期均为 1m 的整数倍——聚合结果数学等价：
open=首根 open、high=区间 max、low=区间 min、close=末根 close、volume=求和。

分桶口径与 tq_stream 实时聚合**完全同口径**（硬要求，2026-11-16 起全部
周期由 1m 本地聚合）：
- 复用 `bar_aggregation.AGG_INTERVALS` 的周期定义与 session 边界
  （`bucket_final_at`）判定桶是否属于真实交易段。60m 桶跨 10:15 小节休息、
  午休/夜盘收盘/无夜盘时段的桶不生成；3m/30m/4h 同样只保留与交易段有交集
  的桶，桶结束时刻取该桶最后一个交易段结束（不是自然右边界）。
- day 不在本脚本生成：day 层是 backfill 写入的完整日线（16:30），
  实时 day 聚合只补当日且带首根完整性守卫。
- 未知品种没有静态 session 表：回退自然对齐 resample（不能整品种过滤成空
  文件），与实时 fail-closed 不出大周期的差异只影响未注册品种。

用法：
    python3 scripts/data/build_intervals.py                 # 全品种
    python3 scripts/data/build_intervals.py --symbols rb,i  # 指定品种

合并口径（review S2）：默认保留既有官方分钟 K（同 ts 不从 1m 覆盖），
1m 聚合只补既有数据没有的空白 ts；1m 缺根桶不得覆盖已有行。`--replace`
才整文件按 1m 聚合重建（1m 时间约定修正后必须用）。

`--replace-start YYYY-MM-DD`（或 ISO datetime）用于自动修复：只允许 1m
聚合覆盖 `ts >= replace_start` 的既有派生行；早于该时刻的既有行原样保留，
晚于该时刻但 1m 聚合没有的既有行也保留（不删除）。自动修复链路只使用
`--replace-start`，禁止退化成本全量 `--replace`。
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import known_symbols
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    AGG_INTERVALS,
    bucket_final_at,
    expected_minutes,
    interval_name,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_LEGACY,
    BAR_SOURCE_TICK,
    BAR_SOURCES,
    load_bars_df,
    normalize_bar_source,
    save_bars,
)
from futures_trading.trading.infrastructure.trading_sessions import (
    static_sessions,
)

logger = logging.getLogger(__name__)

# 所有分钟周期均从 1m 直接聚合生成（与实时 tq_stream 共用 AGG_INTERVALS）；
# day 由 backfill 的真实日线提供，不在本脚本生成（避免盘中聚合覆盖历史日线）。
TARGETS_1M = {
    name: minutes for name, minutes in AGG_INTERVALS.items() if name != "day"
}
# 会话探测基准日：2026-11-09 是周一。`bucket_final_at` 只依赖桶起点的
# weekday 与时刻（session 表静态），因此可把每个 (weekday, 时:分) 归一到
# 该基准日，避免对每个历史桶重复计算（每品种至多 7×288 种组合）。
_SESSION_PROBE_MONDAY = datetime(2026, 11, 9)


def _resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """自然时钟左对齐分桶聚合（仅用于无 session 表的未知品种 fallback）。"""
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d = d.sort_values("ts").set_index("ts")
    # label="left"：对齐快期/tqsdk 的**起点**标注惯例（15m: 09:00…10:00、10:30…；
    # 60m: 09:00/10:00/11:00/13:00/14:00/21:00/22:00）。CFFEX 金融 09:30 开盘，
    # 首根 1m 落在 09:00 桶中间，左标签仍为 09:00（与 reconcile_intervals.py
    # 桶起点回退同口径）。1m 数据已统一为
    # START 戳且干净，休盘 [10:15,10:30) 无 bar 自动丢弃，幽灵 bar 不会复现
    #（历史上出现过的 10:30 幽灵是 END/START 混存所致，非左标签本身的问题）
    agg = (
        d.resample(f"{minutes}min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["close"])
        .reset_index()
    )
    return agg


def _session_trading_mask(
    bucket_ts: pd.Series, symbol: str, minutes: int
) -> pd.Series:
    """桶起点是否落在真实交易段内（session 边界，与实时聚合同口径）。

    与 `bucket_start` 自然左对齐配合：`bucket_final_at` 返回 None 表示该桶
    没有任何交易段（午休、收盘后、无夜盘时段），必须整桶丢弃，不能像纯
    resample 那样把非交易时段的脏 1m 混进桶里。
    """
    key = (
        bucket_ts.dt.day_of_week * 1440
        + bucket_ts.dt.hour * 60
        + bucket_ts.dt.minute
    )
    trading: dict[int, bool] = {}
    for value in key.dropna().unique():
        weekday, minute_of_day = divmod(int(value), 1440)
        probe = _SESSION_PROBE_MONDAY + timedelta(days=weekday, minutes=minute_of_day)
        trading[int(value)] = bucket_final_at(symbol, probe, minutes) is not None
    return key.map(trading).fillna(False).astype(bool)


def _empty_agg(columns: tuple[str, ...]) -> pd.DataFrame:
    """构造与聚合结果同列的空 DataFrame（保持下游合并逻辑可用）。"""
    return pd.DataFrame({column: pd.Series(dtype="float64") for column in columns})


def _with_bar_identity(
    frame: pd.DataFrame, symbol: str, minutes: int
) -> pd.DataFrame:
    """给聚合结果补 ``symbol`` / ``interval_minutes`` 两列。

    ``save_bars`` 对缺列只补 None（通用容错），但派生文件的新行必须自带
    身份：否则下游按 symbol/interval 过滤/校验会看到 NaN，且再次落盘会把
    身份永久丢失。值只由本次聚合的品种与目标周期决定，不依赖源 1m 列。
    """
    result = frame.copy()
    if result.empty:
        result["symbol"] = pd.Series(dtype="object")
        result["interval_minutes"] = pd.Series(dtype="int64")
        return result
    result["symbol"] = symbol
    result["interval_minutes"] = int(minutes)
    return result


def _normalized_sources(frame: pd.DataFrame) -> pd.Series:
    """1m 行的受控来源（CTP-B）：缺列/NaN/未知值按 legacy。"""
    if "source" not in frame.columns:
        return pd.Series(
            [BAR_SOURCE_LEGACY] * len(frame), index=frame.index, dtype="object"
        )
    values = frame["source"].astype("string").fillna(BAR_SOURCE_LEGACY).str.lower()
    return values.map(
        lambda value: value if value in BAR_SOURCES else BAR_SOURCE_LEGACY
    )


def _aggregate_session(df1: pd.DataFrame, symbol: str, minutes: int) -> pd.DataFrame:
    """按交易时段分桶聚合分钟周期，与实时 `MultiIntervalAggregator` 同口径。

    - 桶起点：自然左对齐（等价 `bucket_start`）；
    - 桶有效性：`bucket_final_at`（10:15 小节休息不是 60m 桶结束；午休/
      收盘/无夜盘时段整桶丢弃）；
    - 桶内口径与 `aggregate_bucket` 一致：open=首根、high/low 极值、
       close=末根、volume 求和、open_interest=末根原值（不跳过 NaN）、
       contract=末根非空值、series=末根原值（1m 无 series 时结果为空）。
    """
    d = df1.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d = d.sort_values("ts", kind="stable")
    d = d[d["ts"].notna()]
    if d.empty:
        return _with_bar_identity(
            _empty_agg(("ts", "open", "high", "low", "close", "volume")),
            symbol,
            minutes,
        )
    d["_bucket"] = d["ts"].dt.floor(f"{minutes}min")
    d = d[_session_trading_mask(d["_bucket"], symbol, minutes).to_numpy()]
    if d.empty:
        return _with_bar_identity(
            _empty_agg(("ts", "open", "high", "low", "close", "volume")),
            symbol,
            minutes,
        )
    # CTP-B：桶内 1m 跨 source 时不出 final（不得写 mixed 行），整桶留 gap；
    # 旧文件无 source 列时全部按 legacy，不会误判混源。
    d["_source"] = _normalized_sources(d)
    grouped = d.groupby("_bucket", sort=True)
    base = grouped.agg(
        high=("high", "max"),
        low=("low", "min"),
        volume=("volume", "sum"),
    )
    head = grouped.head(1).set_index("_bucket").reindex(base.index)
    tail = grouped.tail(1).set_index("_bucket").reindex(base.index)
    agg = pd.DataFrame(index=base.index)
    agg["open"] = head["open"].to_numpy()
    agg["high"] = base["high"].to_numpy()
    agg["low"] = base["low"].to_numpy()
    agg["close"] = tail["close"].to_numpy()
    agg["volume"] = base["volume"].to_numpy()
    # OI 取桶内末根原值（实时 aggregate_bucket 用 last.open_interest，
    # 不按非空值回退）；contract 取桶内最后一个**非空**值（实时用
    # `if bar.contract` 从后往前找），空串与 NaN 都视为缺失，换月边界一致。
    if "open_interest" in tail.columns:
        agg["open_interest"] = tail["open_interest"].to_numpy()
    if "contract" in d.columns:
        labels = d["contract"].astype("string").fillna("")
        candidates = d["contract"].where(labels.str.len() > 0)
        agg["contract"] = (
            candidates.groupby(d["_bucket"], sort=True)
            .last()
            .reindex(base.index)
            .to_numpy()
        )
    # series 是实际价格来源序列：从桶内最后一根 1m 原样继承（不取非空值，
    # 末根没有 series 时该桶即为空）；1m 文件没有 series 列时不生成该列。
    if "series" in d.columns:
        agg["series"] = tail["series"].to_numpy()
    # CTP-B：已知来源按 ctp > tq > tdx 传播（优先级与设计 §5.3 一致）。
    # legacy 只与“未知”合并（均按 legacy 处理），不参与 mixed 判定；只有
    # 同一桶同时出现 ctp 与 tq 才视为跨源，整桶剔除留 gap，不得生成 mixed
    # 行（INV-CTP-06/08）。旧 legacy 行不会永久剔除该桶。
    flags = {
        source: (d["_source"] == source)
        .groupby(d["_bucket"], sort=True)
        .any()
        .reindex(base.index)
        .fillna(False)
        .to_numpy()
        for source in ("ctp", "tq", "tdx", BAR_SOURCE_TICK)
    }
    agg["source"] = BAR_SOURCE_LEGACY
    # Wave T：桶内含 tick 末根 → 派生桶也是 provisional 终态（source=tick），
    # 定稿来源（tq/ctp/tdx）不得把同桶 tick 冒充成已定稿；mixed ctp/tq 仍剔除。
    for source in ("tdx", "tq", "ctp", BAR_SOURCE_TICK):
        agg.loc[flags[source], "source"] = source
    mixed = flags["ctp"] & flags["tq"]
    if mixed.any():
        logger.warning(
            "%s %s：%d 个桶 ctp/tq 跨源，跳过不写（留 gap 待同源补齐）",
            symbol,
            interval_name(minutes),
            int(mixed.sum()),
        )
        agg = agg[~mixed]
    return _with_bar_identity(
        agg.reset_index().rename(columns={"_bucket": "ts"}), symbol, minutes
    )


def _attach_source_columns(
    df1: pd.DataFrame, agg: pd.DataFrame, minutes: int, symbol: str
) -> pd.DataFrame:
    """把 1m 源行的 contract/open_interest/series（区间末值）挂到聚合结果上。

    F-104：只在 1m 聚合实际覆盖的 ts 上赋值。历史行（1m 未覆盖的 ts）的
    contract/OI/series 由合并阶段原样保留，不能被整列 reindex 覆盖成 NaN 或连续码。
    仅用于无 session 表的未知品种 fallback；已知品种由 `_aggregate_session` 直接输出。
    """
    if agg.empty:
        return agg
    work = df1.assign(ts=pd.to_datetime(df1["ts"])).sort_values("ts").set_index("ts")
    work["_source"] = _normalized_sources(work)
    for column in ("contract", "open_interest", "series"):
        if column not in work.columns:
            continue
        # 不做 ffill：换月边界某桶全 NaN 时向前填充会用旧合约/旧 OI 冒充
        # 当前桶；NaN 留给 combine_first 用同 ts 历史值补齐，无历史值则保持
        # NaN 由 _check_no_nan_overwrite / 数据校验暴露。
        values = (
            work[column]
            .resample(f"{minutes}min", label="left", closed="left")
            .last()
            .reindex(agg["ts"])
        )
        agg[column] = values.to_numpy()
    # CTP-B：已知来源按 ctp > tq > tdx 传播；legacy 只与未知合并，不参与
    # mixed 判定。只有同桶同时出现 ctp 与 tq 才整桶剔除（留 gap），不得生成
    # mixed 行；旧 legacy 行不会导致该桶永久缺失。
    flags: dict[str, pd.Series] = {}
    for source in ("ctp", "tq", "tdx", BAR_SOURCE_TICK):
        flags[source] = (
            (work["_source"] == source)
            .resample(f"{minutes}min", label="left", closed="left")
            .max()
            .reindex(agg["ts"])
            .fillna(False)
            .astype(bool)
        )
    agg["source"] = BAR_SOURCE_LEGACY
    for source in ("tdx", "tq", "ctp", BAR_SOURCE_TICK):
        agg.loc[flags[source].to_numpy(), "source"] = source
    mixed = (flags["ctp"] & flags["tq"]).to_numpy()
    if mixed.any():
        logger.warning(
            "%s %s：%d 个桶 ctp/tq 跨源，跳过不写（留 gap）",
            symbol,
            interval_name(minutes),
            int(mixed.sum()),
        )
        agg = agg[~mixed]
    return agg


def _check_no_nan_overwrite(
    before: pd.DataFrame, after: pd.DataFrame, columns: tuple[str, ...]
) -> None:
    """合并自检：before 中非空的列值不得在 after 中变成 NaN。

    F-104：1m 聚合只能覆盖它实际覆盖的 ts；若历史行的 contract/OI/series 被清空，
    说明覆盖逻辑回归——直接抛错阻止写盘（fail-closed），不要静默落 NaN。
    入参 DataFrame 的索引均为 ts。
    """
    for column in columns:
        if column not in before.columns or column not in after.columns:
            continue
        previous = before[column]
        current = after[column].reindex(previous.index)
        overwritten = (previous.notna() & current.isna()).to_numpy()
        if overwritten.any():
            first = previous.index[overwritten][0]
            raise ValueError(f"{column} 被 NaN 覆盖（首个 ts={first}），拒绝写入 {column}")


def _aggregate_intervals(df1: pd.DataFrame, symbol: str) -> dict[str, pd.DataFrame]:
    """生成该品种全部目标周期（session 边界周期 + 自然对齐周期）。"""
    session_aware = bool(static_sessions(symbol))
    if not session_aware:
        # 未知品种：没有 session 表就无法判定桶边界。宁可按自然对齐产出数据，
        # 也不能整品种过滤成空文件（会静默丢历史）；实时聚合对未知品种
        # fail-closed 不出大周期，此差异只影响未注册品种。
        logger.warning(
            "%s: 无静态 session 表，分钟周期回退自然对齐（与实时口径可能不一致）",
            symbol,
        )
    result: dict[str, pd.DataFrame] = {}
    for interval, minutes in TARGETS_1M.items():
        if session_aware:
            result[interval] = _aggregate_session(df1, symbol, minutes)
        else:
            result[interval] = _attach_source_columns(
                df1, _resample(df1, minutes), minutes, symbol
            )
        # fallback 路径同样必须带身份列；已知品种在 _aggregate_session 内已设置，
        # 这里统一兜底一次，保证所有新写行 symbol/interval_minutes 非空。
        result[interval] = _with_bar_identity(result[interval], symbol, minutes)
    return result


def _incomplete_last_bucket(
    df1: pd.DataFrame,
    symbol: str,
    minutes: int,
    agg: pd.DataFrame,
) -> tuple[pd.Timestamp, list[datetime]] | None:
    """最后桶 1m 是否完整；不完整返回 (bucket, missing)，完整/不可判返回 None。

    只守卫**最后桶**，不做全库行为变化：完整历史桶仍按既有合并逻辑处理。
    未知品种（无静态 session）无法枚举 expected，返回 None（保持原行为）。
    """
    if agg.empty or "ts" not in agg.columns or not static_sessions(symbol):
        return None
    last_ts = pd.to_datetime(agg["ts"]).max()
    if pd.isna(last_ts):
        return None
    bucket = pd.Timestamp(last_ts).floor(f"{minutes}min")
    bucket_end = bucket + pd.Timedelta(minutes=minutes)
    one_ts = pd.to_datetime(df1["ts"]).dropna()
    actual = {
        stamp.to_pydatetime()
        for stamp in one_ts
        if bucket <= stamp < bucket_end
    }
    expected = expected_minutes(
        symbol, bucket.to_pydatetime(), bucket_end.to_pydatetime()
    )
    missing = sorted(expected - actual)
    return (bucket, missing) if missing else None


def _coerce_replace_start(
    value: str | date | datetime | pd.Timestamp | None,
) -> pd.Timestamp | None:
    """把 --replace-start 参数规整为 Timestamp；非法值抛 ValueError。

    支持日期（``YYYY-MM-DD``）、ISO datetime 以及测试传入的 date/datetime。
    """
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value
    if isinstance(value, datetime):
        return pd.Timestamp(value)
    if isinstance(value, date):
        return pd.Timestamp(datetime.combine(value, datetime.min.time()))
    try:
        return pd.Timestamp(datetime.fromisoformat(str(value).strip()))
    except ValueError as exc:
        raise ValueError(
            f"--replace-start 非法（应为 YYYY-MM-DD 或 ISO datetime）：{value!r}"
        ) from exc


def _merge_existing(
    existing: pd.DataFrame, agg_indexed: pd.DataFrame, replace_start: pd.Timestamp
) -> pd.DataFrame:
    """按 replace-start 合并：仅允许覆盖 ``ts >= replace_start`` 的既有行。

    分两段处理，避免整文件覆盖删除健康历史：
    - ``ts < replace_start``：既有行优先，1m 聚合只补空白 ts（与默认合并一致）；
    - ``ts >= replace_start``：1m 聚合优先覆盖同 ts，聚合缺失的既有 ts 保留。
    """
    older = existing[existing.index < replace_start]
    newer = existing[existing.index >= replace_start]
    agg_older = agg_indexed[agg_indexed.index < replace_start]
    agg_newer = agg_indexed[agg_indexed.index >= replace_start]

    # 旧段：existing 优先（combine_first 以 existing 为基准），agg 只补空白 ts。
    if older.empty:
        merged_older = agg_older.copy()
    else:
        merged_older = older.combine_first(agg_older)
        # combine_first 会用 agg 的 source 填充既有行上的 NaN；显式恢复旧行
        # source，保证 replace_start 之前的历史行不被写成 tq/ctp。
        merged_older.loc[older.index, "source"] = older["source"].to_numpy()
        _check_no_nan_overwrite(
            older, merged_older, ("contract", "open_interest", "series")
        )

    # 新段：agg 优先覆盖同 ts；agg 没有的 ts 用 existing 原样保留（不删除）。
    merged_newer = agg_newer.combine_first(newer)
    if merged_older.empty and merged_newer.empty:
        return merged_older
    if merged_older.empty:
        return merged_newer.sort_index()
    if merged_newer.empty:
        return merged_older.sort_index()
    return pd.concat([merged_older, merged_newer]).sort_index()


def build_symbol(
    symbol: str,
    replace: bool = False,
    replace_start: str | date | datetime | pd.Timestamp | None = None,
) -> int:
    df1 = load_bars_df(symbol, "1m")
    if df1 is None or df1.empty:
        return 0
    if replace and replace_start is not None:
        raise ValueError("--replace 与 --replace-start 互斥")
    start = _coerce_replace_start(replace_start)
    written = 0
    # 从 1m 直接聚合生成所有目标周期
    for interval, agg in _aggregate_intervals(df1, symbol).items():
        if agg.empty:
            continue
        minutes = TARGETS_1M[interval]
        incomplete = _incomplete_last_bucket(df1, symbol, minutes, agg)
        merge_agg = agg
        if incomplete is not None:
            bucket, missing = incomplete
            logger.warning(
                "incomplete_bucket %s %s %s 缺 %d 根 1m（首个 %s）："
                "不写/不覆盖最后桶，保留既有行",
                symbol,
                interval,
                bucket.isoformat(),
                len(missing),
                missing[0].strftime("%H:%M") if missing else "-",
            )
            merge_agg = agg[pd.to_datetime(agg["ts"]) != bucket]
        # S2（review P0）：默认合并 = 既有官方分钟 K 优先，1m 聚合只补
        # 既有数据没有的 ts。1m 缺根时聚合出的 open/high/low 已失真，绝不
        # 覆盖已有行；--replace 才按 1m 聚合整文件重建（1m 时间约定修正后）。
        # --replace-start 只覆盖 start 之后的派生行，自动修复链路必须使用它。
        #
        # 已知限制（D2 review）：``--replace`` 下 ``existing=None``，若最后桶
        # 因 1m 不完整被移除，整文件写入会连带删除既有该桶行（与 INV-D-4
        # 的“不覆盖既有行”相悖）。设计页已禁用 ``--replace`` 走自动修复
        # 链路（只用 ``--replace-start``），此处不改变行为，仅记录风险。
        existing = None if replace else load_bars_df(symbol, interval)
        if merge_agg.empty and (existing is None or existing.empty):
            logger.warning(
                "%s %s：最后桶 1m 不完整且无既有数据，跳过写入（不生成半成品桶）",
                symbol,
                interval,
            )
            continue
        if existing is not None and not existing.empty:
            existing = existing.copy()
            existing["ts"] = pd.to_datetime(existing["ts"])
            existing = (
                existing.sort_values("ts")
                .drop_duplicates(subset=["ts"], keep="last")
                .set_index("ts")
            )
            # CTP-B：旧行 source 只按自身列判定（缺列/NaN/未知 → legacy），
            # 绝不能用 1m 聚合的 source 去填充既有行（旧行保持 legacy，不重写）。
            if "source" in existing.columns:
                existing["source"] = [
                    normalize_bar_source(value) for value in existing["source"]
                ]
            else:
                existing["source"] = BAR_SOURCE_LEGACY
            existing_source = existing["source"].copy()
            agg_indexed = merge_agg.set_index("ts")
            added = int((~agg_indexed.index.isin(existing.index)).sum())
            kept = int(existing.index.isin(agg_indexed.index).sum())
            if start is None:
                # existing 优先（combine_first 以 existing 为基准），agg 只补空白
                # ts；既有行的 OHLCV/contract/OI/source 全部原样保留。
                merged = existing.combine_first(agg_indexed)
                # combine_first 会用 agg 的 source 填充既有行上的 NaN；显式恢复
                # 既有行 source，保证旧行不被写成 tq/ctp。
                merged.loc[existing.index, "source"] = existing_source.to_numpy()
                _check_no_nan_overwrite(
                    existing, merged, ("contract", "open_interest", "series")
                )
            else:
                merged = _merge_existing(existing, agg_indexed, start)
                # replace-start 新段允许覆盖，但旧段仍必须通过 NaN 守卫。
                _check_no_nan_overwrite(
                    existing, merged, ("contract", "open_interest", "series")
                )
            logger.info(
                "%s %s：%s保留既有 %d 行，补充空白 %d 行",
                symbol,
                interval,
                f"replace-start={start} " if start is not None else "",
                kept,
                added,
            )
            merge_agg = merged.reset_index().sort_values("ts").reset_index(drop=True)
        else:
            logger.info(
                "%s %s：%s %d 行",
                symbol,
                interval,
                "--replace 整文件替换" if replace else "无既有数据，写入",
                len(merge_agg),
            )
        save_bars(merge_agg, symbol, interval)
        written += 1
    return written


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [build_intervals] %(message)s")
    parser = argparse.ArgumentParser(
        description="从 1m 直接生成全部分钟周期 K 线（3m/5m/15m/30m/60m/4h）"
    )
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全品种）")
    parser.add_argument(
        "--replace",
        action="store_true",
        help=(
            "整文件按 1m 聚合替换（默认保留既有官方分钟 K，只补空白 ts）；"
            "仅用于离线数据修复/重建，禁止纳入实时链路"
        ),
    )
    parser.add_argument(
        "--replace-start",
        default=None,
        metavar="DATE",
        help=(
            "只允许 1m 聚合覆盖该日期/时刻及之后的既有派生行（YYYY-MM-DD 或 "
            "ISO datetime）；更早的行与聚合缺失的行原样保留。自动修复链路使用"
        ),
    )
    args = parser.parse_args()
    if args.replace and args.replace_start:
        parser.error("--replace 与 --replace-start 互斥，自动修复请只用 --replace-start")
    try:
        replace_start = _coerce_replace_start(args.replace_start)
    except ValueError as exc:
        parser.error(str(exc))
    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    total = 0
    for sym in symbols:
        n = build_symbol(sym, replace=args.replace, replace_start=replace_start)
        total += n
        if n:
            print(f"  {sym}: 生成 {n} 个周期", flush=True)
    print(f"[完成] 共生成 {total} 个品种/周期组合")
    return 0


if __name__ == "__main__":
    sys.exit(main())
