"""@owner test
@scope probe
@stability oneoff
@since 2026-11-15
@doc scripts/bench/README.md

TQ tick 订阅压测：测量订阅 → 队列 → 聚合链路的吞吐与健康度。

支持两种模式：
- 真实 TQ（默认）：同步 TqApi + get_quote_list 订阅，凭据只从环境变量
  ``TQ_USER`` / ``TQ_PASS`` 读取，绝不打印、不落盘。
- ``--dry-run``：本地合成 tick，无第三方依赖、无网络，周日可自测脚本本身。

指标：tick/s、到达间隔 p95、分发延迟 p95、队列积压、RSS、重连次数、
1m/3m/15m 聚合条数。聚合复用生产 ``BarAggregator``（与 tq_stream 同构）。

本脚本只读行情、只在内存统计：不写 Redis / Parquet / 数据库，不影响
业务运行时。报告默认仅打印，``--json-out`` 可选落盘（建议 /tmp）。

用法见 scripts/bench/README.md 与 ``--help``。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import math
import os
import queue
import random
import sys
import threading
import time
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 生产同构依赖：BarAggregator / Tick / 注册表。仅在需要时加入 sys.path，
# 导入失败则降级到内置轻量聚合器（dry-run 仍可独立运行）。
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_SRC = _REPO_ROOT / "backend" / "src"

BarAggregator: Any = None
Tick: Any = None
Price: Any = None
Quantity: Any = None
known_symbols: Any = None
get_instrument: Any = None

if _BACKEND_SRC.is_dir() and str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))
try:  # 需要区分“生产聚合器可用/不可用”
    from futures_trading.common.instrument_registry import get_instrument, known_symbols
    from futures_trading.common.market_data_dto import Tick
    from futures_trading.common.types import Price, Quantity
    from futures_trading.trading.infrastructure.market_data.bar_aggregator import BarAggregator
except Exception as _exc:  # noqa: BLE001 - 缺依赖时降级为 dry-run，不阻断脚本启动
    BarAggregator = None
    Tick = None
    Price = None
    Quantity = None
    known_symbols = None
    get_instrument = None
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"
else:
    _IMPORT_ERROR = ""

DEFAULT_INTERVALS = (1, 3, 15)


# ---------------------------------------------------------------------------
# 轻量指标工具
# ---------------------------------------------------------------------------
def read_rss_kb(field_name: str = "VmRSS") -> int:
    """读 /proc/self/status 的 RSS（kB）。非 Linux 返回 0。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(field_name + ":"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def percentile(values: list[float], pct: float) -> float | None:
    """线性近似分位数（排序后取 ceil(pct*n)-1）。空样本返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[idx]


def _dec(value: Any) -> Decimal | None:
    """宽松解析行情数值；缺失/NaN/非法返回 None（不按 0 兜底）。"""
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _quote_to_tick(symbol: str, quote: Any) -> Any:
    """TQ Quote → production Tick；字段缺失时返回 None。"""
    raw_ts = str(getattr(quote, "datetime", "") or "")
    last = _dec(getattr(quote, "last_price", None))
    if not raw_ts or last is None:
        return None
    try:
        ts = datetime.fromisoformat(raw_ts)
    except ValueError:
        return None
    if ts.tzinfo is not None:  # 容器 TZ=Asia/Shanghai，统一本地 naive
        ts = ts.astimezone().replace(tzinfo=None)
    volume = _dec(getattr(quote, "volume", None)) or Decimal(0)
    oi = _dec(getattr(quote, "open_interest", None)) or Decimal(0)
    try:
        return Tick(
            symbol=symbol,
            ts=ts,
            last_price=Price(last),
            volume=Quantity(volume),
            open_interest=Quantity(oi),
        )
    except (ArithmeticError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 聚合器封装：生产 BarAggregator 优先，缺失时回落内置分桶实现
# ---------------------------------------------------------------------------
class FallbackAggregator:
    """与 BarAggregator 相同的“周期切换即闭合”语义（仅用于缺依赖 dry-run）。"""

    def __init__(self, symbol: str, interval_minutes: int) -> None:
        self.symbol = symbol
        self.interval_minutes = interval_minutes
        self._bucket: datetime | None = None

    def on_tick(self, tick: Any) -> bool:
        ts = tick.ts
        midnight = ts.replace(hour=0, minute=0, second=0, microsecond=0)
        minutes = int((ts - midnight).total_seconds() // 60)
        bucket = midnight + timedelta(minutes=minutes - minutes % self.interval_minutes)
        closed = self._bucket is not None and bucket != self._bucket
        self._bucket = bucket
        return closed


class AggregatorSet:
    """每 (品种, 周期) 一个聚合器；feed 返回本次闭合的周期列表。"""

    def __init__(self, symbols: list[str], intervals: tuple[int, ...]) -> None:
        self.intervals = intervals
        factory = BarAggregator if BarAggregator is not None else FallbackAggregator
        self._aggs: dict[tuple[str, int], Any] = {
            (symbol, interval): factory(symbol, interval)
            for symbol in symbols
            for interval in intervals
        }

    def feed(self, symbol: str, tick: Any) -> list[int]:
        closed: list[int] = []
        for interval in self.intervals:
            agg = self._aggs.get((symbol, interval))
            if agg is None:
                continue
            if agg.on_tick(tick):
                closed.append(interval)
        return closed


# ---------------------------------------------------------------------------
# 统计容器
# ---------------------------------------------------------------------------
@dataclass
class ProducerStats:
    produced: int = 0
    dropped: int = 0
    reconnects: int = 0
    subscriptions: int = 0
    connect_error: str = ""
    last_error: str = ""


@dataclass
class ConsumerStats:
    symbols: list[str]
    intervals: tuple[int, ...]
    received: int = 0
    bars: dict[int, int] = field(default_factory=dict)
    per_symbol: dict[str, int] = field(default_factory=dict)
    arrival_ms: dict[str, array] = field(default_factory=dict)
    latency_ms: array = field(default_factory=lambda: array("d"))
    last_arrival: dict[str, float] = field(default_factory=dict)
    _aggs: AggregatorSet = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._aggs = AggregatorSet(self.symbols, self.intervals)

    def record(self, symbol: str, recv_ts: float, enq_ts: float, tick: Any) -> list[int]:
        now = time.monotonic()
        self.received += 1
        self.per_symbol[symbol] = self.per_symbol.get(symbol, 0) + 1
        # 到达间隔用生产端 recv_ts（不受队列积压/消费者抖动影响）
        prev = self.last_arrival.get(symbol)
        if prev is not None:
            self.arrival_ms.setdefault(symbol, array("d")).append((recv_ts - prev) * 1000.0)
        self.last_arrival[symbol] = recv_ts
        self.latency_ms.append((now - enq_ts) * 1000.0)
        closed = self._aggs.feed(symbol, tick)
        for interval in closed:
            self.bars[interval] = self.bars.get(interval, 0) + 1
        return closed


# ---------------------------------------------------------------------------
# 行情源
# ---------------------------------------------------------------------------
class SyntheticSource:
    """合成 tick 源：按每品种速率产生 tick；行情时间可倍速推进以验证聚合。"""

    def __init__(
        self,
        symbols: list[str],
        on_tick: Any,
        stop: threading.Event,
        deadline: float,
        rate_per_symbol: float,
        sim_speed: float,
        seed: int,
    ) -> None:
        self.symbols = symbols
        self.on_tick = on_tick
        self.stop = stop
        self.deadline = deadline
        self.rate = rate_per_symbol
        self.sim_speed = sim_speed
        self.rng = random.Random(seed)

    def run(self) -> None:
        start = time.monotonic()
        wall_start = datetime.now()
        step = 1.0 / self.rate
        next_due = {symbol: start for symbol in self.symbols}
        price = {symbol: 3000 + idx * 10 for idx, symbol in enumerate(self.symbols)}
        volume = {symbol: 0 for symbol in self.symbols}
        oi = {symbol: 1000 for symbol in self.symbols}
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            now = time.monotonic()
            for symbol in self.symbols:
                due = next_due[symbol]
                if now < due:
                    continue
                # 行情时间按 sim_speed 推进（默认 1.0 = 真实时间）
                ts = wall_start + timedelta(seconds=(due - start) * self.sim_speed)
                price[symbol] += self.rng.choice((-2, -1, 0, 1, 2))
                volume[symbol] += self.rng.randint(1, 20)
                oi[symbol] += self.rng.randint(-3, 3)
                tick = Tick(
                    symbol=symbol,
                    ts=ts,
                    last_price=Price(Decimal(price[symbol])),
                    volume=Quantity(Decimal(volume[symbol])),
                    open_interest=Quantity(Decimal(oi[symbol])),
                )
                self.on_tick(symbol, tick)
                next_due[symbol] = due + step
            sleep_for = min(next_due.values()) - time.monotonic()
            if sleep_for > 0:
                time.sleep(min(sleep_for, 0.02))


class TqSource:
    """真实 TQ 源：同步 TqApi 循环，断线后指数退避重连。"""

    def __init__(
        self,
        symbols: list[str],
        tq_symbols: list[str],
        on_tick: Any,
        stop: threading.Event,
        deadline: float,
        stats: ProducerStats,
    ) -> None:
        self.symbols = symbols
        self.tq_symbols = tq_symbols
        self.on_tick = on_tick
        self.stop = stop
        self.deadline = deadline
        self.stats = stats
        self.user = os.environ.get("TQ_USER", "")
        self.password = os.environ.get("TQ_PASS", "")

    def run(self) -> None:
        import tqsdk  # 真实模式才需要（容器内已安装）

        attempt = 0
        backoff = 1.0
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            try:
                self._stream(tqsdk, attempt)
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - 网络/配额/协议异常均触发重连
                if self.stop.is_set() or time.monotonic() >= self.deadline:
                    break
                self.stats.reconnects += 1
                self.stats.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                print(
                    f"[tick_load] 连接中断，{backoff:.0f}s 后重连（第 {self.stats.reconnects} 次）",
                    file=sys.stderr,
                )
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 10.0)
            attempt += 1

    def _stream(self, tqsdk: Any, attempt: int) -> None:
        api = tqsdk.TqApi(auth=tqsdk.TqAuth(self.user, self.password))
        try:
            quotes = dict(zip(self.symbols, api.get_quote_list(self.tq_symbols), strict=True))
            self.stats.subscriptions = len(quotes)
            if attempt == 0:
                print(f"[tick_load] TQ 订阅就绪：{len(quotes)} 品种", file=sys.stderr)
            while not self.stop.is_set() and time.monotonic() < self.deadline:
                timeout = max(0.05, min(0.5, self.deadline - time.monotonic()))
                try:
                    api.wait_update(deadline=time.time() + timeout)
                except TypeError:
                    # 极老 tqsdk 不支持 deadline：交给外层 daemon 线程随进程退出
                    api.wait_update()
                for symbol, quote in quotes.items():
                    if api.is_changing(quote):
                        tick = _quote_to_tick(symbol, quote)
                        if tick is not None:
                            self.on_tick(symbol, tick)
        finally:
            # 关闭失败不覆盖主错误（重连由外层统计）
            with contextlib.suppress(Exception):
                api.close()


# ---------------------------------------------------------------------------
# 参数与品种解析
# ---------------------------------------------------------------------------
def _match_symbols(raw: list[str], known: list[str]) -> tuple[list[str], list[str]]:
    """大小写不敏感匹配注册品种（同 tq_stream），返回 (命中, 跳过)。"""
    by_lower = {s.lower(): s for s in known}
    hit: list[str] = []
    skipped: list[str] = []
    for item in raw:
        text = item.strip()
        if not text:
            continue
        resolved = text if text in by_lower.values() else by_lower.get(text.lower())
        (hit if resolved else skipped).append(resolved or text)
    return hit, skipped


def _tq_symbol(symbol: str) -> str:
    inst = get_instrument(symbol)
    return f"KQ.m@{inst.exchange.value}.{symbol}"


def resolve_symbols(args: argparse.Namespace) -> tuple[list[str], list[str] | None]:
    """返回 (品种列表, TQ 代码列表)；dry-run 时 TQ 代码为 None。"""
    if args.dry_run:
        if args.symbols:
            symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
        else:
            symbols = [f"SYM{i:02d}" for i in range(1, args.count + 1)]
        return symbols, None

    if known_symbols is None:
        raise SystemExit("[tick_load] 真实模式需要 backend/src 可导入（BarAggregator/注册表）")
    known = sorted(known_symbols())
    if args.symbols:
        symbols, skipped = _match_symbols(args.symbols.split(","), known)
        if skipped:
            print(f"[tick_load] 跳过未注册品种：{','.join(skipped)}", file=sys.stderr)
        if not symbols:
            raise SystemExit("[tick_load] 没有可用品种")
    else:
        symbols = known[: args.count] if args.count else known
    return symbols, [_tq_symbol(s) for s in symbols]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TQ tick 订阅压测（真实 TQ / --dry-run 合成 tick）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--symbols", default="", help="逗号分隔品种；真实模式默认全部注册品种")
    parser.add_argument("--count", type=int, default=0, help="真实模式取前 N 个注册品种；dry-run 合成 N 个")
    parser.add_argument("--duration", type=float, default=600.0, help="压测时长（秒）")
    parser.add_argument("--dry-run", action="store_true", help="合成 tick 自测，不连 TQ")
    parser.add_argument("--rate-per-symbol", type=float, default=8.0, help="dry-run 每品种 tick/s")
    parser.add_argument("--sim-speed", type=float, default=1.0, help="dry-run 行情时间倍速（加速验证聚合）")
    parser.add_argument("--seed", type=int, default=20261115, help="dry-run 随机种子")
    parser.add_argument("--queue-size", type=int, default=200_000, help="有界队列容量")
    parser.add_argument("--sample-interval", type=float, default=0.5, help="队列/RSS 采样间隔（秒）")
    parser.add_argument("--max-p95-ms", type=float, default=2000.0, help="到达间隔 p95 阈值（ms）")
    parser.add_argument("--max-queue", type=int, default=1000, help="队列积压峰值阈值")
    parser.add_argument("--max-rss-mb", type=float, default=600.0, help="RSS 峰值阈值（MB）")
    parser.add_argument("--max-reconnects", type=int, default=2, help="重连次数阈值")
    parser.add_argument("--json-out", default="", help="报告 JSON 落盘路径（建议 /tmp）")
    return parser


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run(args: argparse.Namespace) -> int:
    if args.duration <= 0:
        print("[tick_load] --duration 必须 > 0", file=sys.stderr)
        return 2
    if args.dry_run and args.rate_per_symbol <= 0:
        print("[tick_load] --rate-per-symbol 必须 > 0", file=sys.stderr)
        return 2
    if args.count < 0:
        print("[tick_load] --count 不能为负", file=sys.stderr)
        return 2

    mode = "dry-run" if args.dry_run else "tq"
    if not args.dry_run:
        if not os.environ.get("TQ_USER") or not os.environ.get("TQ_PASS"):
            # 只报变量名，绝不打印值
            print("[tick_load] 缺少 TQ_USER/TQ_PASS 环境变量（凭据只从环境读取）", file=sys.stderr)
            return 2
        if importlib.util.find_spec("tqsdk") is None:
            print("[tick_load] 未安装 tqsdk；真实模式请在 app 容器内运行", file=sys.stderr)
            return 2

    symbols, tq_symbols = resolve_symbols(args)
    intervals = DEFAULT_INTERVALS

    q: queue.Queue[tuple[str, float, float, Any]] = queue.Queue(maxsize=args.queue_size)
    stop = threading.Event()
    producer_stats = ProducerStats()
    consumer_stats = ConsumerStats(symbols=symbols, intervals=intervals)

    def on_tick(symbol: str, tick: Any) -> None:
        recv = time.monotonic()
        try:
            q.put_nowait((symbol, recv, recv, tick))
        except queue.Full:
            producer_stats.dropped += 1
            return
        producer_stats.produced += 1

    start = time.monotonic()
    deadline = start + args.duration

    def consume() -> None:
        while not stop.is_set() or not q.empty():
            try:
                symbol, recv_ts, enq_ts, tick = q.get(timeout=0.2)
            except queue.Empty:
                continue
            consumer_stats.record(symbol, recv_ts, enq_ts, tick)

    consumer = threading.Thread(target=consume, name="consumer", daemon=True)
    consumer.start()

    if args.dry_run:
        source: Any = SyntheticSource(
            symbols, on_tick, stop, deadline, args.rate_per_symbol, args.sim_speed, args.seed
        )
    else:
        source = TqSource(symbols, tq_symbols or [], on_tick, stop, deadline, producer_stats)
    producer = threading.Thread(target=source.run, name="producer", daemon=True)
    producer.start()

    rss_start_kb = read_rss_kb()
    queue_peak = 0
    queue_sum = 0
    queue_samples = 0
    rss_peak_kb = rss_start_kb

    print(
        f"[tick_load] 开始：mode={mode} symbols={len(symbols)} duration={args.duration:.0f}s "
        f"queue={args.queue_size} intervals={'/'.join(str(i) for i in intervals)}m",
        file=sys.stderr,
    )
    try:
        while time.monotonic() < deadline and not stop.is_set():
            time.sleep(min(args.sample_interval, max(0.01, deadline - time.monotonic())))
            size = q.qsize()
            queue_peak = max(queue_peak, size)
            queue_sum += size
            queue_samples += 1
            rss_peak_kb = max(rss_peak_kb, read_rss_kb())
    except KeyboardInterrupt:
        print("[tick_load] 收到中断，提前收尾", file=sys.stderr)

    stopped_at = time.monotonic()
    stop.set()
    producer.join(timeout=8.0)
    consumer.join(timeout=15.0)
    elapsed = time.monotonic() - start
    active_elapsed = stopped_at - start  # 不含停止后的 drain 时间
    rss_end_kb = read_rss_kb()
    rss_peak_kb = max(rss_peak_kb, read_rss_kb("VmHWM"))

    # 汇总到达间隔（合并所有品种样本）。样本过少时 p95 不参与判定。
    all_arrivals: list[float] = []
    for values in consumer_stats.arrival_ms.values():
        all_arrivals.extend(values)
    arrival_p50 = percentile(all_arrivals, 50)
    arrival_p95 = percentile(all_arrivals, 95)
    arrival_max = max(all_arrivals) if all_arrivals else None
    latency_values = list(consumer_stats.latency_ms)
    latency_p50 = percentile(latency_values, 50)
    latency_p95 = percentile(latency_values, 95)

    total = consumer_stats.received
    tick_rate = total / active_elapsed if active_elapsed > 0 else 0.0
    queue_avg = (queue_sum / queue_samples) if queue_samples else 0.0
    rss_start_mb = rss_start_kb / 1024.0
    rss_end_mb = rss_end_kb / 1024.0
    rss_peak_mb = rss_peak_kb / 1024.0
    active = len(consumer_stats.per_symbol)
    per_symbol_rates = sorted(consumer_stats.per_symbol.values())

    failures: list[str] = []
    if total == 0:
        failures.append("no_ticks: 未收到任何 tick（真实模式可能为非交易时段/订阅失败）")
    else:
        if len(all_arrivals) >= 20 and arrival_p95 is not None and arrival_p95 > args.max_p95_ms:
            failures.append(f"p95_interval: {arrival_p95:.1f}ms > {args.max_p95_ms:.0f}ms")
        if queue_peak > args.max_queue:
            failures.append(f"queue_backlog: {queue_peak} > {args.max_queue}")
        if producer_stats.dropped > 0:
            failures.append(f"dropped_ticks: {producer_stats.dropped} > 0")
        if rss_peak_mb > args.max_rss_mb:
            failures.append(f"rss_peak: {rss_peak_mb:.0f}MB > {args.max_rss_mb:.0f}MB")
        if producer_stats.reconnects > args.max_reconnects:
            failures.append(
                f"reconnects: {producer_stats.reconnects} > {args.max_reconnects}"
            )

    report = {
        "mode": mode,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "duration_s": round(elapsed, 2),
        "active_duration_s": round(active_elapsed, 2),
        "symbols_requested": len(symbols),
        "symbols_active": active,
        "subscriptions": producer_stats.subscriptions or len(symbols),
        "intervals_minutes": list(intervals),
        "ticks": {
            "received": total,
            "produced": producer_stats.produced,
            "dropped": producer_stats.dropped,
            "per_sec": round(tick_rate, 2),
            "per_symbol_median": per_symbol_rates[len(per_symbol_rates) // 2] if per_symbol_rates else 0,
            "per_symbol_max": per_symbol_rates[-1] if per_symbol_rates else 0,
        },
        "arrival_interval_ms": {
            "samples": len(all_arrivals),
            "p50": None if arrival_p50 is None else round(arrival_p50, 2),
            "p95": None if arrival_p95 is None else round(arrival_p95, 2),
            "max": None if arrival_max is None else round(arrival_max, 2),
        },
        "dispatch_latency_ms": {
            "samples": len(latency_values),
            "p50": None if latency_p50 is None else round(latency_p50, 3),
            "p95": None if latency_p95 is None else round(latency_p95, 3),
        },
        "queue": {
            "capacity": args.queue_size,
            "peak": queue_peak,
            "avg": round(queue_avg, 2),
            "last": q.qsize(),
        },
        "rss_mb": {
            "start": round(rss_start_mb, 1),
            "end": round(rss_end_mb, 1),
            "peak": round(rss_peak_mb, 1),
            "delta": round(rss_end_mb - rss_start_mb, 1),
        },
        "reconnects": producer_stats.reconnects,
        "last_error": producer_stats.last_error,
        "bars": {f"{interval}m": consumer_stats.bars.get(interval, 0) for interval in intervals},
        "thresholds": {
            "max_p95_ms": args.max_p95_ms,
            "max_queue": args.max_queue,
            "max_rss_mb": args.max_rss_mb,
            "max_reconnects": args.max_reconnects,
        },
        "verdict": {"pass": not failures, "failures": failures},
    }

    _print_report(report)
    if args.json_out:
        path = Path(args.json_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[tick_load] 报告已写入 {path}", file=sys.stderr)

    return 0 if not failures else 1


def _fmt(value: Any, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value}{suffix}"


def _print_report(report: dict[str, Any]) -> None:
    ticks = report["ticks"]
    arrival = report["arrival_interval_ms"]
    latency = report["dispatch_latency_ms"]
    queue_info = report["queue"]
    rss = report["rss_mb"]
    bars = report["bars"]
    print("\n===== tick 订阅压测报告 =====")
    print(f"模式           : {report['mode']}")
    print(f"时长           : {report['active_duration_s']}s（含收尾 {report['duration_s']}s）")
    print(
        f"品种           : 请求 {report['symbols_requested']} / 活跃 {report['symbols_active']}"
        f" / 订阅 {report['subscriptions']}"
    )
    print(
        f"tick           : {ticks['received']} 条，{ticks['per_sec']} tick/s"
        f"（每品种中位 {ticks['per_symbol_median']}，最大 {ticks['per_symbol_max']}）"
    )
    print(f"丢弃           : {ticks['dropped']}")
    print(
        f"到达间隔 p95   : {_fmt(arrival['p95'], ' ms')}"
        f"（p50 {_fmt(arrival['p50'])}, max {_fmt(arrival['max'])}, n={arrival['samples']}）"
    )
    print(
        f"分发延迟 p95   : {_fmt(latency['p95'], ' ms')}"
        f"（p50 {_fmt(latency['p50'])}, n={latency['samples']}）"
    )
    print(f"队列积压       : peak {queue_info['peak']} / avg {queue_info['avg']} / capacity {queue_info['capacity']}")
    print(
        f"RSS            : start {rss['start']}MB / end {rss['end']}MB"
        f" / peak {rss['peak']}MB / delta {rss['delta']}MB"
    )
    print(f"重连次数       : {report['reconnects']}")
    print("聚合条数       : " + " / ".join(f"{key} {value}" for key, value in bars.items()))
    if report["last_error"]:
        print(f"最近错误       : {report['last_error']}")
    if report["verdict"]["pass"]:
        print("判定           : PASS")
    else:
        print("判定           : FAIL")
        for item in report["verdict"]["failures"]:
            print(f"  - {item}")
    print("==============================\n")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if BarAggregator is None:
        print(f"[tick_load] 生产 BarAggregator 不可用，使用内置聚合器（{_IMPORT_ERROR}）", file=sys.stderr)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
