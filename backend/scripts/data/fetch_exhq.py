#!/usr/bin/env python3
"""通达信扩展行情(ExHq)取数——定时任务主数据源（2026-10-27 起替代 tqsdk）。

协议背景（服务器情报来自 github.com/injoyai/tdx，2026-10 实测可用）：
- 扩展行情是独立服务（端口 7727），服务器取自通达信客户端 connect.cfg [DSHOST]
  段；pytdx/mootdx 自带列表已过期，勿用
- 匿名协议（无登录、无账号并发限制、无会话品种配额）——tqsdk 免费源的
  限流/挂死问题天然规避
- 市场号与本地 .lc1/.day 文件同构：28=郑商所 29=大商所 30=上期所（含上期能源
  与集运指数）47=中金所 66=广期所；请求代码 = 品种大写 + L8（主力连续），
  落盘 contract 标签统一小写（如 rbl8，F-105）
- 分钟戳为 END 时刻（15:00）→ normalize_tdx_time 归一为 tqsdk START 约定
- 分钟 bar 自带 position 持仓量（本地 .lc1 没有）与 trade 成交量
- 无 JR/LR/PM/RI/WH（稻谷麦类，市场几乎无成交）——这 5 个无任何 TDX 来源

用法示例：
  python3 scripts/data/fetch_exhq.py --symbols jd,al --intervals 1m,day --only-today \
      --target-day 2026-11-06
  # --target-day 由 backfill 显式传入；缺省时按本地日历推算，绝不用源数据 max
  # （源可能含未开盘占位日，会把目标日推成未来日期，F-90）。
"""

import argparse
import contextlib
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import import_tdx

from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS as NO_SOURCE,
)
from futures_trading.common.instrument_registry import (
    get_instrument,
)
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    latest_completed_trading_day,
    next_trading_day,
    trading_day_of,
)
from futures_trading.processes import derived_repair
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_COLUMNS,
    DATA_ROOT,
    is_import_protected_source,
    load_bars_df,
    normalize_contract_label,
)

EX_MARKET = {"SHFE": 30, "INE": 30, "DCE": 29, "CZCE": 28, "CFFEX": 47, "GFEX": 66}
EX_HOSTS = [
    "116.205.143.214",  # 广州双线1（injoyai/tdx 实测首选）
    "124.71.223.19",  # 广州双线2
    "113.45.175.47",  # 广州双线4
    "175.24.47.69",  # 上海双线7
    "112.74.214.43",  # 北京双线1
]
CATEGORY = {"1m": 8, "day": 4}  # ExHq K 线类型（实测 8=1 分钟、4=日线）
PAGE = 50  # 服务端单次上限（2026-10-29 实测收紧：80 返回空、50 正常；原 700 已失效）
# 单交易日分钟 bar 上限：金银/原油夜盘 21:00–02:30 约 555 根、铜铝等约 465 根。
# --only-today 时若仍按调用方 max_bars（如 400）截断，会丢掉最早一段夜盘（F-91）。
ONLY_TODAY_MIN_BARS = 600
# 目标日模式下的日线取数下限：源可能含多个未开盘占位日（如周五+周一），
# 只取 1~3 根时会看不到真正的目标交易日（F-90）。
TARGET_DAY_MIN_DAY_BARS = 30


def _fetch_bars_paged(api, category: int, market: int, code: str, max_bars: int) -> list | None:
    """分页拉取：start=0 为最新一页，向后翻页拼接，直到取满或取尽。"""
    all_bars: list = []
    start = 0
    while len(all_bars) < max_bars:
        bars = api.get_instrument_bars(category, market, code, start, PAGE)
        if not bars:
            break
        all_bars = list(bars) + all_bars  # 新页在前
        start += len(bars)
        if len(bars) < PAGE:
            break  # 取尽
    # TDX 返回升序（旧→新）——取最新 max_bars 根（[:max_bars] 会拿到最旧的！）
    return all_bars[-max_bars:] if all_bars else None


def connect():
    """按序尝试服务器，返回已连接的 TdxExHq_API。"""
    from pytdx.exhq import TdxExHq_API

    last: Exception | None = None
    for host in EX_HOSTS:
        try:
            api = TdxExHq_API()
            if api.connect(ip=host, port=7727, time_out=10):
                print(f"[连接] {host}:7727", flush=True)
                return api
        except Exception as exc:  # noqa: BLE001 - 单个 ExHq 服务器连接失败换下一台，全部失败才抛出
            last = exc
    raise ConnectionError(f"ExHq 全部服务器不可达: {last}")


def _today(today: str | None = None) -> pd.Timestamp:
    """数据写入上限日（默认容器本地日期）。"""
    return pd.Timestamp(today).normalize() if today else pd.Timestamp(datetime.now().date())


def _resolve_target_day(now: datetime | None = None) -> pd.Timestamp:
    """未显式给目标日时的默认交易日（最近已完成的交易日）。

    用交易日历判定（周末/法定节假日/调休），凌晨 00:00~08:00 日盘未开始时
    自动回退上一交易日。禁止用源数据 max 推断——ExHq 会返回未开盘交易日的
    占位 bar（F-90）。
    """
    return pd.Timestamp(latest_completed_trading_day(now))


def _trading_day_of(ts: pd.Timestamp) -> pd.Timestamp:
    """自然时间戳 → 所属交易日（21:00 后归下一交易日；非交易日归下一交易日）。

    - 21:00+ 夜盘属于下一交易日（周五夜盘 → 周一）；
    - 凌晨 bar 的交易日是它自然日所在交易日：周六凌晨 → 周一（周五夜盘跨零点），
      普通交易日凌晨 → 当天；
    - 节假日当天不可能是交易日，顺延到下一交易日。

    交易日判定统一走 `common.trading_calendar`，不再按周末硬编码。
    """
    day = ts.date()
    if ts.hour >= 21 or not is_trading_day(day):
        return pd.Timestamp(next_trading_day(day))
    return pd.Timestamp(day)


def _filter_by_target_day(df: pd.DataFrame, interval: str, target: pd.Timestamp) -> pd.DataFrame:
    """只保留目标交易日的 bar：day 按自然日，分钟按交易日归属（含前夜盘）。"""
    if df.empty:
        return df
    if interval == "day":
        return df[df["ts"].dt.normalize() == target]
    return df[df["ts"].map(lambda t: _trading_day_of(t) == target)]


def _drop_future_bars(df: pd.DataFrame, label: str, today: pd.Timestamp) -> pd.DataFrame:
    """丢弃 ts.date() > today 的未来日期 bar（源占位日/归一失败的 fail-open 防线）。"""
    if df.empty:
        return df
    future = df["ts"].dt.normalize() > today
    if bool(future.any()):
        print(
            f"[未来日期] {label}: 丢弃 {int(future.sum())} 根（最大 {df.loc[future, 'ts'].max()} > {today.date()}）",
            flush=True,
        )
        return df[~future]
    return df


def fetch_one(
    api,
    symbol: str,
    interval: str,
    only_today: bool,
    max_bars: int,
    suffix: str = "L8",
    target_day: str | None = None,
    today: str | None = None,
) -> pd.DataFrame | None:
    """取单品种单周期的 L8/L7 连续序列，返回归一化后的 ATS 标准列。

    target_day（或 only_today 的默认目标日）是**唯一**的日期基准：日线只保留
    该自然日，分钟线只保留属于该交易日的窗口（含前一晚 21:00 起夜盘）。
    绝不使用源数据 max 推断目标日——ExHq 含未开盘占位日时会写错未来日期（F-90）。
    """
    inst = get_instrument(symbol)
    market = EX_MARKET.get(inst.exchange.value)
    if market is None:
        return None
    target = pd.Timestamp(target_day).normalize() if target_day else None
    if target is None and only_today:
        target = _resolve_target_day()
    code = symbol.upper() + suffix
    # 分钟线目标日必须覆盖整个交易日（含最早夜盘），不能被较小 max_bars
    # 在分页取数阶段就截掉（F-91）；日线也得往前多取几根，避免只剩占位日（F-90）。
    if target is None:
        effective_max = max_bars
    elif interval == "day":
        effective_max = max(max_bars, TARGET_DAY_MIN_DAY_BARS)
    else:
        effective_max = max(max_bars, ONLY_TODAY_MIN_BARS)
    bars = _fetch_bars_paged(api, CATEGORY[interval], market, code, effective_max)
    if not bars:
        return None
    df = pd.DataFrame(bars)
    df["ts"] = pd.to_datetime(
        df[["year", "month", "day", "hour", "minute"]].rename(
            columns={"year": "year", "month": "month", "day": "day", "hour": "hour", "minute": "minute"}
        )
    )
    df["symbol"] = symbol
    df["interval_minutes"] = 1440 if interval == "day" else 1
    # 写入侧统一小写（F-105/P2-12）：RB2701→rb2701、RBL8→rbl8；L8/L7 仍不是可交易真实合约。
    df["contract"] = normalize_contract_label(symbol + suffix)
    # series（实际价格来源序列）= 本次拉取的 L8/L7 序列本身，与 contract 同值。
    df["series"] = df["contract"]
    # source 显式标记 ExHq/TDX 来源（现有合法枚举 tdx；旧合并行保持原值不动）。
    df["source"] = "tdx"
    df = df.rename(columns={"trade": "volume", "position": "open_interest"})
    if interval == "day":
        # 日线不做 END→START 偏移：ExHq 日线的 datetime 是 15:00（收盘时刻），
        # 若按分钟规则 -1 分钟会变成 14:59 → 与 tqsdk 日线（00:00）重复成两条
        df["ts"] = df["ts"].dt.normalize()
        df = df.drop_duplicates(subset=["ts"], keep="last").sort_values("ts")
    else:
        # 时间约定归一（与 TDX 本地导入一致）：夜盘移回前一交易日自然日 + END→START 戳
        calendar = sorted(df["ts"].dt.normalize().dt.date.unique())
        df = import_tdx.normalize_tdx_time(df, calendar)
    if target is not None:
        df = _drop_future_bars(df, f"{symbol} {suffix} {interval}", _today(today))
        df = _filter_by_target_day(df, interval, target)
    if df.empty:
        return None
    df = df.sort_values("ts").tail(effective_max)
    return df.reset_index(drop=True)


def _secondary_path(symbol: str, interval: str) -> Path:
    return DATA_ROOT / "bars_l7" / interval / f"{symbol}.parquet"


def _save_secondary(df: pd.DataFrame, symbol: str, interval: str) -> None:
    path = _secondary_path(symbol, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for col in BAR_COLUMNS:
        if col not in out.columns:
            out[col] = None
    out = out[BAR_COLUMNS]
    tmp = path.with_name(path.name + ".tmp")
    out.to_parquet(tmp, index=False)
    import os

    os.replace(tmp, path)


def merge_save(
    df: pd.DataFrame,
    symbol: str,
    interval: str,
    replace: bool,
    suffix: str = "L8",
) -> None:
    """与现有数据合并（TQSDK 真主力行保留，TDX 缺失处补齐；replace 则整段覆盖）。

    写入前拒绝未来日期（fail-closed）：只检查本次从源拿到的新数据，不检查
    既有文件——既有文件可能已含历史污染，不能用它阻止正常补缺（F-90）。
    """
    future = pd.to_datetime(df["ts"]).dt.normalize() > _today()
    if bool(future.any()):
        raise ValueError(f"拒绝写入未来日期 bar：{symbol} {interval} 最大 {pd.to_datetime(df['ts']).max()}")
    if suffix == "L7":
        path = _secondary_path(symbol, interval)
        old = pd.read_parquet(path) if path.exists() else None
        if old is not None and not old.empty and not replace:
            old = old.copy()
            old["ts"] = pd.to_datetime(old["ts"])
            df = (
                pd.concat([old, df], ignore_index=True)
                .drop_duplicates(subset=["ts"], keep="last")
                .sort_values("ts")
                .reset_index(drop=True)
            )
        _save_secondary(df, symbol, interval)
        return
    if not replace:
        old = load_bars_df(symbol, interval)
        if old is not None and not old.empty:
            old = old.copy()
            old["ts"] = pd.to_datetime(old["ts"])
            # 来源优先级 ctp > tq > tdx > legacy：已有 TQ/CTP 行不得被 ExHq(TDX)
            # 以同 ts 覆盖；TDX 只补缺失 ts 或覆盖 legacy/tdx/tick。
            new_ts = pd.to_datetime(df["ts"])
            if "source" in old.columns:
                protected = {
                    pd.Timestamp(ts)
                    for ts, src in zip(old["ts"], old["source"], strict=True)
                    if is_import_protected_source(src)
                }
            else:
                protected = set()
            incoming = df.loc[~new_ts.isin(protected)].copy()
            incoming["source"] = "tdx"
            df = (
                pd.concat([old, incoming], ignore_index=True)
                .drop_duplicates(subset=["ts"], keep="last")  # 仅非保护来源被新行覆盖
                .sort_values("ts")
                .reset_index(drop=True)
            )
    import_tdx.save_bars_atomic(df, symbol, interval)


def _open_dirty_client() -> Any:
    """建立 dirty 写入 Redis 连接；失败返回 None（调用方按 dirty_mark_failed 处理）。"""
    try:
        import redis

        from futures_trading.common.settings import settings

        return redis.from_url(settings.redis_url, decode_responses=True)
    except Exception as exc:  # noqa: BLE001 - 由调用方计入 dirty_mark_failed
        print(f"[错误] 派生 dirty Redis 连接失败：{exc}", flush=True)
        return None


def _dirty_late_moments(df: pd.DataFrame) -> list[datetime]:
    """按交易日分组，取每组最早 1m ts 作为 dirty ``late_ts``。

    单个交易日的 1m 写入常含**前一晚 21:00 起夜盘**；若只取 ``df["ts"].max()``
    （日盘 14:59），``dirty_start_days`` 会以日盘自然日为下界，漏掉前夜盘桶
    （INV-D-3/6 的 12-10 夜盘覆盖 bug）。按交易日取 min 保证每个受影响交易
    日的 ``--replace-start`` 都覆盖其窗口起点；跨多交易日的长区间写入各生成
    一条 entry，``dirty_start_days`` 取最早者。
    """
    stamps = pd.to_datetime(df["ts"]).dropna()
    if stamps.empty:
        raise ValueError("写入 1m 无有效 ts")
    earliest: dict[date, datetime] = {}
    for stamp in stamps:
        moment = pd.Timestamp(stamp).to_pydatetime()
        try:
            day = trading_day_of(moment)
        except TradingCalendarError as exc:
            raise ValueError(f"交易日历不可用：{exc}") from exc
        current = earliest.get(day)
        if current is None or moment < current:
            earliest[day] = moment
    return [earliest[day] for day in sorted(earliest)]


def mark_backfill_dirty(client: Any, symbol: str, df: pd.DataFrame) -> bool:
    """1m 补写/更新后写 dirty（触发派生周期重建）；返回是否成功。

    ``late_ts`` 按交易日取该日最早写入的 1m（含前夜盘），修复下界才能覆盖
    整个交易日窗口；幂等由 ``derived_repair.mark_dirty`` 的
    (interval, late_ts) 合并保证。
    """
    if client is None:
        return False
    try:
        moments = _dirty_late_moments(df)
        for moment in moments:
            derived_repair.mark_dirty(
                client,
                symbol,
                late_interval="1m",
                late_ts=moment,
                reason="backfill_1m",
            )
        return True
    except Exception as exc:  # noqa: BLE001 - dirty 失败必须上报，不能静默
        print(f"  [错误] dirty_mark_failed {symbol}：{exc}", flush=True)
        return False


def _write_report(path: str, payload: dict[str, object]) -> None:
    """原子写 --report-json（回报 writes，便于 backfill/运维核对）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def main() -> int:
    parser = argparse.ArgumentParser(description="通达信扩展行情取数（匿名，主力连续 L8）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种；缺省=全部注册品种")
    parser.add_argument("--intervals", default="1m,day")
    parser.add_argument("--max-bars", type=int, default=700, help="最多根数；分钟线 --only-today 时下限 600")
    parser.add_argument("--only-today", action="store_true", help="仅保留最新交易日")
    parser.add_argument(
        "--target-day",
        default="",
        help="目标交易日 YYYY-MM-DD（backfill 显式传入；缺省时按本地日历推算，绝不用源 max）",
    )
    parser.add_argument("--replace", action="store_true", help="整段覆盖（默认与现有数据合并）")
    parser.add_argument("--with-secondary", action="store_true", help="同时抓取次主连 L7 到 data/bars_l7")
    parser.add_argument(
        "--report-json",
        default="",
        help="写入回报 JSON 路径（symbol/interval/ts/rows + dirty 结果）",
    )
    args = parser.parse_args()

    from futures_trading.common.instrument_registry import known_symbols

    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    intervals = [i for i in args.intervals.split(",") if i in CATEGORY]
    # ExHq 无行情的品种直接跳过（稻谷麦类）
    no_source = [s for s in symbols if s.upper() in NO_SOURCE]
    symbols = [s for s in symbols if s.upper() not in NO_SOURCE]
    if no_source:
        print(f"[无源] 跳过 ExHq 无行情品种: {','.join(no_source)}", flush=True)

    api = connect()
    ok = 0
    misses: list[str] = []
    rejected = 0
    consec = 0
    breaker = False
    writes: list[dict[str, object]] = []
    dirty_marked: list[str] = []
    dirty_failed: list[str] = []
    dirty_client = _open_dirty_client()
    try:
        for symbol in symbols:
            for interval in intervals:
                suffixes = ("L8", "L7") if args.with_secondary else ("L8",)
                for suffix in suffixes:
                    try:
                        df = fetch_one(
                            api,
                            symbol,
                            interval,
                            args.only_today or bool(args.target_day),
                            args.max_bars,
                            suffix,
                            target_day=args.target_day or None,
                        )
                    except TradingCalendarError as exc:
                        # 日历不可用必须整体 fail-closed，不能被单序列失败吞掉
                        print(f"[错误] 交易日历不可用：{exc}", flush=True)
                        return 1
                    except Exception as exc:  # noqa: BLE001 - 单序列抓取失败记录后跳过，继续其余品种
                        print(f"  [失败] {symbol} {suffix} {interval}: {str(exc)[:60]}", flush=True)
                        df = None
                    if df is None:
                        misses.append(f"{symbol} {suffix} {interval}")
                        consec += 1
                        if consec >= 8:
                            print(f"[熔断] 连续 {consec} 个序列失败，中止（{symbol} 之后）", flush=True)
                            breaker = True
                            break
                        continue
                    consec = 0
                    try:
                        merge_save(df, symbol, interval, args.replace, suffix)
                    except ValueError as exc:  # 未来日期 fail-closed（F-90）
                        print(f"  [拒绝写入] {exc}", flush=True)
                        rejected += 1
                        continue
                    ok += 1
                    write_info = {
                        "symbol": symbol,
                        "suffix": suffix,
                        "interval": interval,
                        "rows": int(len(df)),
                        "ts_min": str(pd.to_datetime(df["ts"]).min()),
                        "ts_max": str(pd.to_datetime(df["ts"]).max()),
                    }
                    writes.append(write_info)
                    # 1m 补写/更新后必须写 dirty；L7 不驱动派生周期，不写。
                    if interval == "1m" and suffix == "L8":
                        if mark_backfill_dirty(dirty_client, symbol, df):
                            dirty_marked.append(symbol)
                        else:
                            dirty_failed.append(symbol)
                    print(
                        f"  [进度 {ok}] {symbol} {suffix} {interval} {len(df)} 根 {df['ts'].min()} ~ {df['ts'].max()}",
                        flush=True,
                    )
            if breaker:
                break
    finally:
        with contextlib.suppress(Exception):
            api.close()
        if dirty_client is not None:
            with contextlib.suppress(Exception):
                dirty_client.close()

    print(f"[完成] ExHq 写入 {ok} 个组合，未取到 {len(misses)} 个", flush=True)
    if misses:
        print("  未取到: " + ", ".join(misses), flush=True)
    if dirty_marked:
        print(f"[dirty] 1m 补写已标记 {len(dirty_marked)} 个品种", flush=True)
    if dirty_failed:
        print(
            f"[失败] dirty_mark_failed {len(dirty_failed)} 个品种：" + ",".join(sorted(set(dirty_failed))),
            flush=True,
        )
    if args.report_json:
        try:
            _write_report(
                args.report_json,
                {
                    "generated_at": datetime.now().isoformat(),
                    "writes": writes,
                    "dirty_marked": sorted(set(dirty_marked)),
                    "dirty_failed": sorted(set(dirty_failed)),
                    "misses": misses,
                    "rejected": rejected,
                },
            )
        except OSError as exc:
            print(f"[失败] 写入 report-json 失败：{exc}", flush=True)
            return 1
    if rejected:
        print(f"[失败] 拒绝写入未来日期 {rejected} 个组合", flush=True)
        return 1
    if dirty_failed:
        # backfill 以退出码判断批次失败：Redis 不可用时必须 exit 1，不能静默。
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
