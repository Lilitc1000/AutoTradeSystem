"""派生周期修复共享服务（maintenance 与 repair_worker 的唯一实现）。

职责边界：
- 统一写入/读取 tq_stream、backfill 的 dirty 标记
  （``{prefix}:md:derived_dirty:{symbol}``，值为 JSON list，含 reason）；
- 只对 dirty 品种调用 ``build_intervals.py --symbols ... --replace-start``，
  并以 dirty entry 最早 late_ts 日期为下界，禁止退化成全库重建或全量
  ``--replace``；
- 派生内容/血缘检查与交易日窗口推导委托 ``derived_consistency``（numeric/
  lineage/skipped 结构化报告），本模块只负责 dirty 生命周期与重建调度；
- 清除已修复且通过一致性检查的品种脏标记（compare-and-delete，保留期间新写入）。

并发安全：maintenance 与 repair_worker 共用本服务。
- 全量 ``build_intervals.py``（maintenance）与逐品种 ``--replace-start`` 修复共用
  ``{prefix}:md:derived_build_lock`` 全局构建锁：持锁期间不得有任何派生文件写入，
  二者互斥；
- 同一 symbol 重建前还必须拿到 ``{prefix}:md:derived_repair_lock:{symbol}``
  跨进程锁；释放锁一律校验 token，避免误删他人锁；
- 全局锁只在顶层获取一次，``repair_symbols`` 内部持全局锁时不再重复获取，
  避免嵌套死锁。
Redis 不可用时读取/加锁/清理默认 fail-soft（只告警），不能阻断
maintenance/worker 的核心流程。两个明确的 fail-closed 例外：
1. maintenance 的全量构建——无法确认互斥时必须 fail-closed（由
   ``run_full_build`` 返回 False）；
2. 策略启动新鲜度门禁使用的 ``read_dirty_entries_strict``——Redis 异常/超时
   或 dirty 值损坏（解析/格式异常、缺少或非法 ``late_interval``、entry
   ``symbol`` 与 key 后缀不一致；历史残留 ``day`` 仍按约定告警跳过）直接抛错，
   由调用方 fail-closed；同时该严格连接设置有限 socket connect/read 超时。
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from futures_trading.processes.derived_consistency import (
    DERIVED_INTERVALS,
    dirty_start_days,
    incomplete_last_minute,
)

logger = logging.getLogger("derived_repair")

# 迟到 1m 待重建派生周期的品种标记（tq_stream 写、本服务清）。
DERIVED_DIRTY_KEY = "md:derived_dirty"
# dirty entry TTL：覆盖一个长假；每次写回刷新，修复前不会提前过期。
DERIVED_DIRTY_TTL_SECONDS = 7 * 24 * 3600
# 同一品种 7 天内迟到次数异常时保留最新条目，防 Redis 值无限增长。
DERIVED_DIRTY_MAX_ENTRIES = 500
# 跨进程 per-symbol 修复锁：maintenance 与 repair_worker 共用同一 key。
DERIVED_REPAIR_LOCK_KEY = "md:derived_repair_lock"
# 全局构建锁：全量 build_intervals 与逐品种 --replace-start 修复互斥，避免并发写同一
# 品种的派生文件。只由 maintenance 全量构建与 repair_symbols 顶层获取。
DERIVED_BUILD_LOCK_KEY = "md:derived_build_lock"
# 1m 补写同样需要重建依赖它的派生周期：dirty entry 允许用 ``1m`` 作为触发
# 周期，但不允许 day（day 由 backfill 提供，不在本修复链内）。
DIRTY_TRIGGER_INTERVALS = frozenset({*DERIVED_INTERVALS, "1m"})
BUILD_INTERVALS_SCRIPT = "scripts/data/build_intervals.py"
REPAIR_TIMEOUT_SECONDS = 3600
# 锁 TTL 必须覆盖一次重建子进程的最长执行时间，避免重建过程中锁提前过期。
REPAIR_LOCK_TTL_SECONDS = REPAIR_TIMEOUT_SECONDS + 60
# 严格读（策略启动新鲜度门禁）Redis connect/read 超时：避免半开/挂起无限等待。
STRICT_REDIS_TIMEOUT_SECONDS = 3.0
# 全量构建锁 TTL 覆盖一次全量 build 的最坏耗时；进程崩溃后最多 4 小时自动过期，
# 避免永久占锁。
GLOBAL_BUILD_LOCK_TTL_SECONDS = 4 * 3600
# maintenance 拿不到全局锁时的默认等待（秒）：给正在进行的修复留出完成窗口；
# 超时后 fail-closed 跳过当天 lifecycle/verify。worker 不等待（立即延后）。
GLOBAL_BUILD_LOCK_WAIT_SECONDS = 600.0
GLOBAL_BUILD_LOCK_POLL_SECONDS = 1.0
FULL_BUILD_COMMAND = ["python3", BUILD_INTERVALS_SCRIPT]
# 同一品种 1m/末桶缺口日志的进程内节流（30 分钟一条，不引入 Redis 状态）。
# 进程重启后从零计时；缺口本身由 dirty 保留，节流只影响日志量。
INCOMPLETE_LOG_INTERVAL_SECONDS = 30 * 60
_INCOMPLETE_LOG_AT: dict[str, datetime] = {}


def _log_incomplete_deferred(symbol: str, reason: str, *, now: datetime | None = None) -> bool:
    """记录一次 1m/末桶缺口 deferred；同品种 30 分钟内只打印一条。

    返回是否实际打印。缺口不 build、不清 dirty，由 backfill/实时补写或
    TQ 末根补拉后自动恢复；节流仅避免 repair_worker 每 60s 对同一缺口刷屏。
    """
    moment = now or datetime.now()
    previous = _INCOMPLETE_LOG_AT.get(symbol)
    if previous is not None and moment - previous < timedelta(seconds=INCOMPLETE_LOG_INTERVAL_SECONDS):
        return False
    _INCOMPLETE_LOG_AT[symbol] = moment
    logger.warning("derived_repair=INCOMPLETE reason=incomplete_1m symbol=%s：%s", symbol, reason)
    return True


@dataclass(frozen=True)
class RepairOutcome:
    """一轮按 symbol 加锁后的修复结果。

    - ``repaired``：成功重建、可进入一致性检查/清脏的品种；
    - ``deferred``：本轮未尝试（锁被其它进程占用或 Redis 不可用），保留脏标记；
    - ``incomplete``：1m/末桶未补齐，本轮不 build、不清脏，等补齐后自动恢复
      （与 ``deferred`` 分开计数：前者是修复前置条件未满足，后者是互斥等待）；
    - ``failed``：拿到锁但重建子进程失败/异常，保留脏标记待下轮重试。
    """

    repaired: list[str]
    deferred: list[str]
    failed: list[str]
    incomplete: list[str] = field(default_factory=list)


def _redis_connection(*, strict: bool = False) -> Any:
    """建立 decode_responses 的 Redis 连接（调用方负责 close）。

    ``strict=True`` 供策略启动新鲜度门禁使用：设置有限 socket connect/read
    超时，Redis 半开/挂起时抛超时而不是无限阻塞；其它 fail-soft 路径保持
    默认连接参数。
    """
    import redis

    from futures_trading.common.settings import settings

    kwargs: dict[str, Any] = {"decode_responses": True}
    if strict:
        kwargs["socket_connect_timeout"] = STRICT_REDIS_TIMEOUT_SECONDS
        kwargs["socket_timeout"] = STRICT_REDIS_TIMEOUT_SECONDS
    return redis.from_url(settings.redis_url, **kwargs)


def _redis_key(name: str) -> str:
    """按项目统一前缀生成 key（与 tq_stream 的 ``channel()`` 同构）。"""
    from futures_trading.common.settings import settings

    return f"{settings.redis_key_prefix}:{name}"


def _lock_key(symbol: str) -> str:
    """per-symbol 跨进程修复锁 key。"""
    return _redis_key(f"{DERIVED_REPAIR_LOCK_KEY}:{symbol}")


def _global_build_lock_key() -> str:
    """全局构建锁 key（全量 build 与逐品种修复共用）。"""
    return _redis_key(DERIVED_BUILD_LOCK_KEY)


def _dirty_key(symbol: str) -> str:
    """per-symbol dirty 标记 key。"""
    return _redis_key(f"{DERIVED_DIRTY_KEY}:{symbol}")


def _decode_value(value: object) -> str:
    """统一 str/bytes 客户端返回值。"""
    return value.decode() if isinstance(value, bytes) else str(value)


def is_derived_interval(value: object) -> bool:
    """interval 是否属于可由 1m 重建的派生周期（``day`` 由 backfill 提供）。

    tq_stream 写 dirty 与 derived_repair 读/清都走本判定：day 迟到时不能
    写 dirty，历史残留的 day entry 也不能触发修复命令或清理其它周期。
    """
    return str(value or "").strip() in DERIVED_INTERVALS


def is_dirty_trigger_interval(value: object) -> bool:
    """dirty entry 是否能触发修复：派生周期或 ``1m``（1m 补写触发全派生重建）。

    ``day`` 永远不参与：day 由 backfill 的真实日线提供，重建派生分钟周期
    不能修 day，留着 day entry 只会让脏标记永远无法清除。
    """
    return str(value or "").strip() in DIRTY_TRIGGER_INTERVALS


def merge_dirty_entries(
    existing_raw: object,
    entry: Mapping[str, Any],
    *,
    limit: int = DERIVED_DIRTY_MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """把一条 dirty entry 合并进品种级 list（纯函数，tq_stream/scripts 共用）。

    同一 ``(late_interval, late_ts)`` 只保留首次记录（含首次 created_at 与
    reason）；不同桶追加。旧值损坏/类型不符按空列表处理，不能因为一条坏
    记录丢弃本次标记。超过 ``limit`` 时保留最新条目，防 7 天内异常迟到刷爆
    value。
    """
    entries: list[dict[str, Any]] = []
    if existing_raw:
        try:
            parsed = json.loads(_decode_value(existing_raw))
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            entries = [item for item in parsed if isinstance(item, dict)]

    identity = (str(entry.get("late_interval")), str(entry.get("late_ts")))
    if not any((str(item.get("late_interval")), str(item.get("late_ts"))) == identity for item in entries):
        entries.append(dict(entry))
    if limit > 0 and len(entries) > limit:
        entries = entries[-limit:]
    return entries


def record_dirty_entries(
    client: Any,
    key: str,
    entry: Mapping[str, Any],
    *,
    ttl: int = DERIVED_DIRTY_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """读取-合并-写回品种级 dirty key；返回合并后的完整列表。

    调用方负责捕获 Redis 异常（标记失败不得影响行情主循环）。TTL 每次写回
    刷新，保证修复前标记不会先于长假过期。
    """
    entries = merge_dirty_entries(client.get(key), entry)
    client.set(
        key,
        json.dumps(entries, ensure_ascii=False, default=str),
        ex=ttl,
    )
    return entries


def mark_dirty(
    client: Any,
    symbol: str,
    *,
    late_interval: str,
    late_ts: datetime | str,
    reason: str = "",
    ttl: int = DERIVED_DIRTY_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """统一 dirty 写入入口（symbol/late_interval/late_ts/reason）。

    复用既有 ``{prefix}:md:derived_dirty:{symbol}`` JSON list 格式；同一
    ``(late_interval, late_ts)`` 幂等合并，TTL 刷新。``reason`` 只用于归因
    （late_1m/data_gap/late_final/seed_late/backfill_1m），不参与幂等键。
    """
    clean_symbol = str(symbol or "").strip()
    interval = str(late_interval or "").strip()
    if not clean_symbol:
        raise ValueError("mark_dirty 缺少 symbol")
    if not is_dirty_trigger_interval(interval):
        raise ValueError(f"mark_dirty 不支持的 late_interval={interval!r}（不允许 day）")
    ts_text = late_ts.isoformat() if isinstance(late_ts, datetime) else str(late_ts).strip()
    if not ts_text:
        raise ValueError("mark_dirty 缺少 late_ts")
    entry: dict[str, Any] = {
        "symbol": clean_symbol,
        "late_interval": interval,
        "late_ts": ts_text,
        "created_at": datetime.now().isoformat(),
    }
    if reason:
        entry["reason"] = str(reason)
    return record_dirty_entries(client, _dirty_key(clean_symbol), entry, ttl=ttl)


# 释放锁只在 token 匹配时删除，避免 TTL 过期后误删其它进程重新获取的锁。
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def _acquire_symbol_lock(client: Any, symbol: str, token: str) -> bool:
    """SET NX EX 获取 per-symbol 锁；拿不到返回 False。"""
    return bool(
        client.set(
            _lock_key(symbol),
            token,
            nx=True,
            ex=REPAIR_LOCK_TTL_SECONDS,
        )
    )


def _release_lock(client: Any, key: str, token: str, description: str) -> bool:
    """校验 token 后释放锁（优先 Lua 原子 compare-delete）。

    eval 不可用/异常时回退 get+compare+delete（非原子但不会误删他人锁）；
    连接彻底不可用时只记录，等待 TTL 自然过期。
    """
    try:
        return bool(client.eval(_RELEASE_LOCK_SCRIPT, 1, key, token))
    except Exception as exc:  # noqa: BLE001 - eval 不支持/连接异常时回退校验
        logger.warning("释放%s eval 失败（回退 token 校验）：%s", description, exc)
    try:
        current = client.get(key)
    except Exception as exc:  # noqa: BLE001 - 释放失败只告警，依赖 TTL 过期
        logger.warning("释放%s失败（依赖 TTL 过期）：%s", description, exc)
        return False
    if current is not None and _decode_value(current) == token:
        try:
            client.delete(key)
        except Exception as exc:  # noqa: BLE001 - 锁删除失败依赖 TTL 自然过期，不影响主流程
            logger.warning("释放%s删除失败（依赖 TTL 过期）：%s", description, exc)
            return False
        return True
    return False


def _release_symbol_lock(client: Any, symbol: str, token: str) -> bool:
    """按 token 释放 per-symbol 修复锁。"""
    return _release_lock(client, _lock_key(symbol), token, f"派生修复锁 {symbol}")


def acquire_global_build_lock(
    client: Any,
    wait_seconds: float = 0.0,
    *,
    token: str | None = None,
    ttl_seconds: int = GLOBAL_BUILD_LOCK_TTL_SECONDS,
    poll_interval: float = GLOBAL_BUILD_LOCK_POLL_SECONDS,
) -> str | None:
    """获取全局构建锁，成功返回持有 token，失败/超时/Redis 异常返回 None。

    SET NX EX 带 token；``wait_seconds > 0`` 时按 ``poll_interval`` 重试到超时。
    调用方必须用返回的 token 调 ``release_global_build_lock``。Redis 异常不
    静默：记录 warning 后返回 None，由调用方决定 fail-soft 或 fail-closed。
    """
    lock_token = token or uuid.uuid4().hex
    key = _global_build_lock_key()
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            acquired = bool(client.set(key, lock_token, nx=True, ex=ttl_seconds))
        except Exception as exc:  # noqa: BLE001 - 锁不可用由调用方定 fail-soft/fail-closed
            logger.warning("获取全局构建锁失败（Redis 异常）：%s", exc)
            return None
        if acquired:
            return lock_token
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(max(poll_interval, 0.01), remaining))


def release_global_build_lock(client: Any, token: str) -> bool:
    """按 token 释放全局构建锁（compare-delete，避免误删他人锁）。"""
    return _release_lock(client, _global_build_lock_key(), token, "全局构建锁")


@contextlib.contextmanager
def global_build_lock(
    client: Any,
    wait_seconds: float = 0.0,
    *,
    ttl_seconds: int = GLOBAL_BUILD_LOCK_TTL_SECONDS,
) -> Iterator[str | None]:
    """全局构建锁上下文：``yield`` token；拿不到时 ``yield None``。

    锁在退出时（含异常）按 token 释放；调用方据 ``token is None`` 决定跳过。
    """
    token = acquire_global_build_lock(client, wait_seconds, ttl_seconds=ttl_seconds)
    try:
        yield token
    finally:
        if token is not None:
            release_global_build_lock(client, token)


def _key_symbol(key: object) -> str:
    """从 dirty key 提取品种（支持 bytes 客户端）。"""
    text = key.decode() if isinstance(key, bytes) else str(key)
    return text.rsplit(":", 1)[-1]


def _normalize_entry(raw: Mapping[str, Any], key_symbol: str) -> dict[str, Any] | None:
    """规整单条 dirty entry；symbol 缺失时回退到 key 后缀。"""
    entry = dict(raw)
    symbol = str(entry.get("symbol") or key_symbol).strip()
    if not symbol:
        return None
    entry["symbol"] = symbol
    for field_name in ("late_interval", "late_ts", "created_at"):
        entry.setdefault(field_name, "")
    return entry


def _collect_dirty_entries(connection: Any, *, strict: bool) -> list[dict[str, Any]]:
    """从 Redis 读取并规整全部 dirty entry；``strict`` 控制损坏值处理。

    ``strict=False`` 保留 fail-soft 口径：单 key 解析/格式异常跳过并告警；
    ``strict=True`` 对损坏值直接抛 ValueError（解析/格式异常、缺 symbol、
    entry ``symbol`` 与 key 后缀不一致、缺失/空/未知 ``late_interval``；
    历史残留 ``day`` 仍按约定告警跳过），供策略启动新鲜度门禁 fail-closed。
    """
    pattern = _redis_key(f"{DERIVED_DIRTY_KEY}:*")
    entries: list[dict[str, Any]] = []
    for key in connection.scan_iter(match=pattern):
        symbol_key = _key_symbol(key)
        raw = connection.get(key)
        if raw is None:
            continue
        try:
            payload = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"派生脏标记解析失败（{symbol_key}）：{exc}") from exc
            logger.warning("派生脏标记解析失败（跳过 %s）：%s", symbol_key, exc)
            continue
        if not isinstance(payload, list):
            if strict:
                raise ValueError(f"派生脏标记格式异常（{symbol_key}，期望 JSON list）")
            logger.warning("派生脏标记格式异常（跳过 %s，期望 JSON list）", symbol_key)
            continue
        for item in payload:
            if not isinstance(item, dict):
                if strict:
                    raise ValueError(f"派生脏标记条目格式异常（{symbol_key}，期望 JSON object）")
                continue
            raw_symbol = str(item.get("symbol") or "").strip()
            if strict and raw_symbol and raw_symbol != symbol_key:
                raise ValueError(
                    f"派生脏标记条目 symbol 与 key 不一致（key={symbol_key} entry.symbol={raw_symbol}）"
                )
            entry = _normalize_entry(item, symbol_key)
            if entry is None:
                if strict:
                    raise ValueError(f"派生脏标记条目缺少 symbol（{symbol_key}）")
                continue
            # 防御历史残留：day 不参与修复（day 由 backfill 提供），
            # 只过滤不放回写，保留原 key 由 TTL 自然过期。``1m`` 是合法
            # 触发周期（补写 1m 需要重建全部派生周期）。
            late_interval = str(entry.get("late_interval") or "").strip()
            if not late_interval:
                if strict:
                    raise ValueError(f"派生脏标记条目缺少 late_interval（{symbol_key}）")
                entries.append(entry)
                continue
            if not is_dirty_trigger_interval(late_interval):
                if strict and late_interval != "day":
                    raise ValueError(
                        f"派生脏标记条目 late_interval 非法（{symbol_key}）：{late_interval!r}"
                    )
                logger.warning(
                    "跳过非派生周期脏标记 %s:%s（不触发修复，等待 TTL）",
                    symbol_key,
                    late_interval,
                )
                continue
            entries.append(entry)
    entries.sort(
        key=lambda item: (
            item["symbol"],
            str(item.get("late_ts", "")),
            str(item.get("late_interval", "")),
        )
    )
    return entries


def read_dirty_entries(client: Any | None = None) -> list[dict[str, Any]]:
    """读取全部 dirty entry（symbol/late_interval/late_ts/created_at）。

    Redis 不可用、扫描失败或单条标记解析失败时 fail-soft：返回已读取的
    有效条目或空列表并记录警告。自动修复是补救路径，不能因为 Redis 故障
    阻断 maintenance/worker 的其它工作。
    """
    connection = client
    created = False
    try:
        if connection is None:
            connection = _redis_connection()
            created = True
        return _collect_dirty_entries(connection, strict=False)
    except Exception as exc:  # noqa: BLE001 - Redis 不可用不得影响核心维护
        logger.warning("读取派生脏标记失败（fail-soft，跳过自动重建）：%s", exc)
        return []
    finally:
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()


def read_dirty_entries_strict(client: Any | None = None) -> list[dict[str, Any]]:
    """严格读取全部 dirty entry；Redis 不可用/超时/格式异常直接抛出。

    与 ``read_dirty_entries`` 的差别只在错误处理：后者 fail-soft 返回已读条目
    （空列表不能证明无 dirty），本函数供策略启动新鲜度门禁使用，无法确认
    无脏数据时必须让调用方 fail-closed。自建连接带有限 socket connect/read
    超时（``STRICT_REDIS_TIMEOUT_SECONDS``），由调用方捕获后按退避重试。
    """
    connection = client
    created = False
    try:
        if connection is None:
            connection = _redis_connection(strict=True)
            created = True
        return _collect_dirty_entries(connection, strict=True)
    finally:
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()


def dirty_symbols(entries: Iterable[Mapping[str, Any]]) -> list[str]:
    """从 dirty entry 提取去重排序后的品种列表。"""
    symbols: set[str] = set()
    for entry in entries:
        symbol = str(entry.get("symbol") or "").strip()
        if symbol:
            symbols.add(symbol)
    return sorted(symbols)


def group_dirty_entries(
    entries: Iterable[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """按 symbol 分组 dirty entry。

    maintenance 与 repair_worker 共用，避免各自实现一份分组逻辑。没有
    symbol 的条目丢弃（读取服务已做兜底）。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        item = dict(entry)
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            continue
        item["symbol"] = symbol
        grouped.setdefault(symbol, []).append(item)
    return grouped


def _run_command(cmd: list[str]) -> bool:
    """执行修复子进程（默认 runner；单测可注入替身）。"""
    logger.debug("执行: %s", " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=REPAIR_TIMEOUT_SECONDS,
            cwd="/workspace/backend",
        )
    except Exception as exc:  # noqa: BLE001 - 子进程异常只记录，保留脏标记
        logger.error("派生子进程异常: %s", exc)
        return False
    tail = (result.stdout or "").strip().splitlines()[-3:]
    for line in tail:
        logger.debug("  %s", line)
    if result.returncode != 0:
        logger.error("修复失败(%d): %s", result.returncode, (result.stderr or "")[-300:])
        return False
    return True


def repair_symbols(
    symbols: Iterable[str] | None = None,
    runner: Callable[[list[str]], bool] | None = None,
    *,
    lock_client: Any | None = None,
    global_lock_wait_seconds: float = 0.0,
    entries: Iterable[Mapping[str, Any]] | None = None,
    completeness_checker: (Callable[[str, list[dict[str, Any]]], str | None] | None) = None,
) -> RepairOutcome:
    """逐 symbol 加锁后，用 dirty entry 最早日期做 ``--replace-start`` 修复。

    - 先获取全局构建锁（一次调用只取一次），拿不到 → 全部 ``deferred``；
    - per-symbol 锁被其它进程占用 → 放入 ``deferred``，本轮不重建；
    - 拿到锁但没有有效 late_ts、无法推导修复下界 → 放入 ``failed``，保留
      脏标记（绝不猜全量 ``--replace``）；
    - 拿到锁但 1m/末桶不完整 → 放入 ``incomplete``，本轮不 build、保留脏标记，
      等补齐后自动恢复（不混入 ``deferred``）；
    - 拿到锁但子进程失败/异常 → 放入 ``failed``，保留脏标记；
    - 成功 → 放入 ``repaired``，调用方仍需一致性通过后按 entry 清标记。

    ``symbols`` 与 ``entries`` 至少提供一个；``entries`` 会推导缺失的品种，
    并按品种取最早 late_ts 所属日，命令使用全部可修复品种中的最早日期作为
    ``--replace-start``，只覆盖迟到 1m 影响范围内的派生行。

    Redis 不可用时 fail-soft：全部品种 deferred，不阻断 maintenance 主流程。
    锁在返回前统一按 token 校验释放（异常路径同样释放）；先释放 per-symbol
    锁再释放全局锁，确保全局锁覆盖整个修复期间。
    """
    entry_list = list(entries or [])
    start_days = dirty_start_days(entry_list)
    ordered_set = set(start_days)
    ordered_set.update(str(symbol).strip() for symbol in (symbols or []) if str(symbol).strip())
    ordered = sorted(ordered_set)
    if not ordered:
        logger.debug("derived_repair=SKIP（无脏标记）")
        return RepairOutcome(repaired=[], deferred=[], failed=[])
    connection = lock_client
    created = False
    if connection is None:
        try:
            connection = _redis_connection()
            created = True
        except Exception as exc:  # noqa: BLE001 - Redis 不可用不得阻断维护
            logger.warning(
                "派生修复锁不可用（fail-soft，本轮延后 %d 品种）：%s",
                len(ordered),
                exc,
            )
            return RepairOutcome(repaired=[], deferred=ordered, failed=[])

    acquired: dict[str, str] = {}
    deferred: list[str] = []
    global_token: str | None = None
    try:
        # 全局构建锁只取一次：全量 build 正在运行时，本轮所有品种一律延后。
        global_token = acquire_global_build_lock(connection, global_lock_wait_seconds)
        if global_token is None:
            logger.debug(
                "获取派生修复锁失败（全局构建锁被占用/不可用，fail-soft，本轮延后 %d 品种：%s）",
                len(ordered),
                ",".join(ordered),
            )
            return RepairOutcome(repaired=[], deferred=ordered, failed=[])

        for index, symbol in enumerate(ordered):
            token = uuid.uuid4().hex
            try:
                locked = _acquire_symbol_lock(connection, symbol, token)
            except Exception as exc:  # noqa: BLE001 - Redis 中途故障，余下全部延后
                logger.warning("获取派生修复锁失败 %s（fail-soft）：%s", symbol, exc)
                deferred.extend(ordered[index:])
                break
            if locked:
                acquired[symbol] = token
            else:
                deferred.append(symbol)

        targets = sorted(acquired)
        if not targets:
            logger.debug(
                "derived_repair=DEFERRED（%d 品种被占用/锁不可用：%s）",
                len(deferred),
                ",".join(sorted(deferred)),
            )
            return RepairOutcome(repaired=[], deferred=sorted(deferred), failed=[])

        # 无有效 late_ts 的品种不能猜全量替换：保留脏标记并计入 failed。
        repairable = [symbol for symbol in targets if symbol in start_days]
        missing_days = [symbol for symbol in targets if symbol not in start_days]
        if not repairable:
            logger.error(
                "derived_repair=FAIL（无有效 late_ts，拒绝全量替换，保留脏标记：%s）",
                ",".join(missing_days),
            )
            return RepairOutcome(
                repaired=[],
                deferred=sorted(deferred),
                failed=sorted(missing_days),
            )
        # 前置完整性检查：1m 末根未补齐时 build 的最后桶守卫不会写末桶，
        # 一致性必然 numeric FAIL、dirty 保留、下一轮又整批重建（同输入死循环）。
        # 这里在 build 前按精确交易日窗口检查最后 1m；缺失则本轮 deferred，
        # 保留 dirty，等 backfill/实时补齐后自动恢复。
        check_complete = completeness_checker or incomplete_last_minute
        grouped_entries = group_dirty_entries(entry_list)
        ready: list[str] = []
        incomplete: list[str] = []
        for symbol in repairable:
            try:
                reason = check_complete(symbol, grouped_entries.get(symbol, []))
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                # 检查失败按不完整处理：无法确认 1m 完整时不得重建（fail-closed）。
                reason = f"检查异常：{str(exc)[:120]}"
            if reason:
                incomplete.append(symbol)
                _log_incomplete_deferred(symbol, reason)
            else:
                ready.append(symbol)
        if not ready:
            logger.debug(
                "derived_repair=INCOMPLETE（%d 品种最后 1m 不完整，等补齐后修复：%s）",
                len(incomplete),
                ",".join(incomplete),
            )
            return RepairOutcome(
                repaired=[],
                deferred=sorted(deferred),
                failed=sorted(missing_days),
                incomplete=sorted(incomplete),
            )
        repairable = ready
        replace_start = min(start_days[symbol] for symbol in repairable)
        command = [
            "python3",
            BUILD_INTERVALS_SCRIPT,
            "--symbols",
            ",".join(repairable),
            "--replace-start",
            replace_start.isoformat(),
        ]
        try:
            ok = (runner or _run_command)(command)
        except Exception as exc:  # noqa: BLE001 - 子进程异常只记录，保留脏标记
            logger.error("derived_repair=FAIL 异常（保留脏标记）：%s", exc)
            ok = False

        if not ok:
            logger.error(
                "derived_repair=FAIL（%d 品种：%s）——保留脏标记待下次重试",
                len(repairable),
                ",".join(repairable),
            )
            return RepairOutcome(
                repaired=[],
                deferred=sorted(deferred),
                failed=sorted(set(repairable) | set(missing_days)),
                incomplete=sorted(incomplete),
            )
        logger.debug(
            "derived_repair=OK（%d 品种：%s，replace-start=%s）——等待内容门禁通过后清标记",
            len(repairable),
            ",".join(repairable),
            replace_start.isoformat(),
        )
        if missing_days:
            logger.error(
                "derived_repair=FAIL（%d 品种无有效 late_ts，保留脏标记：%s）",
                len(missing_days),
                ",".join(missing_days),
            )
        if deferred:
            logger.debug(
                "derived_repair=DEFERRED（%d 品种：%s）——锁被占用，下轮重试",
                len(deferred),
                ",".join(sorted(deferred)),
            )
        return RepairOutcome(
            repaired=repairable,
            deferred=sorted(deferred),
            failed=sorted(missing_days),
            incomplete=sorted(incomplete),
        )
    finally:
        for symbol, token in acquired.items():
            _release_symbol_lock(connection, symbol, token)
        if global_token is not None:
            release_global_build_lock(connection, global_token)
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()


def run_full_build(
    runner: Callable[[list[str]], bool],
    *,
    lock_client: Any | None = None,
    wait_seconds: float = GLOBAL_BUILD_LOCK_WAIT_SECONDS,
) -> bool:
    """在全局构建锁内执行一次全量 ``build_intervals.py``。

    返回 True 仅当拿到锁且 runner 成功；Redis 不可用、等待超时或子进程
    失败/异常一律返回 False（调用方 fail-closed，不得在可能并发的数据上
    继续 lifecycle/verify）。锁在 finally 中按 token 释放。
    """
    connection = lock_client
    created = False
    if connection is None:
        try:
            connection = _redis_connection()
            created = True
        except Exception as exc:  # noqa: BLE001 - 无法确认互斥时必须 fail-closed
            logger.error("全局构建锁不可用，无法安全执行全量 build（fail-closed）：%s", exc)
            return False
    token: str | None = None
    try:
        token = acquire_global_build_lock(connection, wait_seconds)
        if token is None:
            logger.error(
                "获取全局构建锁超时/失败，跳过全量 build（fail-closed，等待 %.1fs）",
                wait_seconds,
            )
            return False
        try:
            ok = bool(runner(list(FULL_BUILD_COMMAND)))
        except Exception as exc:  # noqa: BLE001 - 子进程异常按失败处理，锁仍释放
            logger.error("全量 build 子进程异常（fail-closed）：%s", exc)
            return False
        if not ok:
            logger.error("全量 build 失败（fail-closed）")
        return ok
    finally:
        if token is not None:
            release_global_build_lock(connection, token)
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()


def _entry_identity(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """dirty entry 快照身份：只由 tq_stream 写入的三个字段决定。"""
    return (
        str(entry.get("late_interval") or ""),
        str(entry.get("late_ts") or ""),
        str(entry.get("created_at") or ""),
    )


def _partition_expected_entries(
    current: Iterable[object],
    expected: set[tuple[str, str, str]],
) -> tuple[list[object], int]:
    """从当前 list 中挑出匹配快照的 entry；返回保留项与移除数。

    只移除身份匹配的 dict；损坏/非 dict 条目原样保留，避免清理动作
    顺手删除无法比较的数据。
    """
    kept: list[object] = []
    removed = 0
    for item in current:
        if isinstance(item, dict) and _entry_identity(item) in expected:
            removed += 1
        else:
            kept.append(item)
    return kept, removed


def clear_dirty_entries(
    client: Any | None,
    symbol: str,
    expected_entries: Iterable[Mapping[str, Any]],
    *,
    retries: int = 5,
) -> int | None:
    """compare-and-delete 清 dirty：只删本轮快照匹配的 entry。

    读取当前 JSON list，仅移除 ``(late_interval, late_ts, created_at)`` 与
    ``expected_entries`` 完全一致的条目；期间 tq_stream 新写入的条目保留。
    采用 WATCH/MULTI 乐观并发，冲突重试 ``retries`` 次。清空后 DEL key。

    返回实际移除条数（0 表示无匹配/已清）；Redis 不可用/重试耗尽返回
    ``None``，调用方应保留标记等下一轮重试。无身份字段的 entry 不参与
    匹配，避免误删无法比较的新标记。
    """
    clean_symbol = str(symbol).strip()
    expected = {
        identity
        for entry in expected_entries
        if isinstance(entry, Mapping) and is_dirty_trigger_interval(entry.get("late_interval"))
        for identity in [_entry_identity(entry)]
        if identity != ("", "", "")
    }
    if not clean_symbol or not expected:
        return 0
    key = _dirty_key(clean_symbol)
    connection = client
    created = False
    try:
        if connection is None:
            connection = _redis_connection()
            created = True
    except Exception as exc:  # noqa: BLE001 - Redis 不可用 fail-soft
        logger.warning("清理派生脏标记连接失败（保留待下次重试）：%s", exc)
        return None

    try:
        from redis.exceptions import WatchError

        for _ in range(max(1, retries)):
            pipe = connection.pipeline()
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                if raw is None:
                    return 0
                try:
                    payload = json.loads(_decode_value(raw))
                except (TypeError, ValueError) as exc:
                    logger.warning("派生脏标记解析失败 %s（跳过清理）：%s", clean_symbol, exc)
                    return 0
                if not isinstance(payload, list):
                    logger.warning("派生脏标记格式异常 %s（跳过清理）", clean_symbol)
                    return 0
                kept, removed = _partition_expected_entries(payload, expected)
                if removed == 0:
                    return 0
                pipe.multi()
                if kept:
                    pipe.set(
                        key,
                        json.dumps(kept, ensure_ascii=False, default=str),
                        keepttl=True,
                    )
                else:
                    pipe.delete(key)
                pipe.execute()
                logger.debug(
                    "derived_dirty=cleared %s（移除 %d 条，保留 %d 条）",
                    clean_symbol,
                    removed,
                    len(kept),
                )
                return removed
            except WatchError:
                logger.debug("派生脏标记并发修改，重试清理 %s", clean_symbol)
                continue
            finally:
                with contextlib.suppress(Exception):  # reset/unwatch 失败无需处理
                    pipe.reset()
        logger.warning("清理派生脏标记重试耗尽 %s（保留待下次重试）", clean_symbol)
        return None
    except Exception as exc:  # noqa: BLE001 - Redis 不可用 fail-soft
        logger.warning("清理派生脏标记失败 %s（保留待下次重试）：%s", clean_symbol, exc)
        return None
    finally:
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()
