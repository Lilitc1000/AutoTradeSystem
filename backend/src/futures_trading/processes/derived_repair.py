"""派生周期修复共享服务（maintenance 与 repair_worker 的唯一实现）。

职责边界：
- 读取 tq_stream 写入的迟到 1m 脏标记（``{prefix}:md:derived_dirty:{symbol}``，
  值为 JSON list）；
- 只对 dirty 品种调用 ``build_intervals.py --symbols ... --replace-start``，
  并以 dirty entry 最早 late_ts 日期为下界，禁止退化成全库重建或全量
  ``--replace``；
- 比较指定交易日最后桶的派生 OHLCV 与 1m 聚合，供内容门禁复用；
- 清除已修复且通过一致性检查的品种脏标记（compare-and-delete，保留期间新写入）。

并发安全：maintenance 与 repair_worker 共用本服务。
- 全量 ``build_intervals.py``（maintenance）与逐品种 ``--replace-start`` 修复共用
  ``{prefix}:md:derived_build_lock`` 全局构建锁：持锁期间不得有任何派生文件写入，
  二者互斥；
- 同一 symbol 重建前还必须拿到 ``{prefix}:md:derived_repair_lock:{symbol}``
  跨进程锁；释放锁一律校验 token，避免误删他人锁；
- 全局锁只在顶层获取一次，``repair_symbols`` 内部持全局锁时不再重复获取，
  避免嵌套死锁。
Redis 不可用时读取/加锁/清理一律 fail-soft（只告警），不能阻断
maintenance/worker 的核心流程；唯一例外是 maintenance 的全量构建——无法确认
互斥时必须 fail-closed（由 ``run_full_build`` 返回 False）。
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from futures_trading.common.instrument_registry import NO_SOURCE_SYMBOLS
from futures_trading.trading.infrastructure.market_data.parquet_store import load_bars_df

logger = logging.getLogger("derived_repair")

# 迟到 1m 待重建派生周期的品种标记（tq_stream 写、本服务清）。
DERIVED_DIRTY_KEY = "md:derived_dirty"
# 跨进程 per-symbol 修复锁：maintenance 与 repair_worker 共用同一 key。
DERIVED_REPAIR_LOCK_KEY = "md:derived_repair_lock"
# 全局构建锁：全量 build_intervals 与逐品种 --replace-start 修复互斥，避免并发写同一
# 品种的派生文件。只由 maintenance 全量构建与 repair_symbols 顶层获取。
DERIVED_BUILD_LOCK_KEY = "md:derived_build_lock"
# build_intervals 产出的全部分钟周期（day 由 backfill 提供，不在此列）。
DERIVED_INTERVALS: dict[str, int] = {
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
}
# 派生内容一致性容差：价格按最小变动单位留 0.01；成交量按累加误差收敛。
DERIVED_CONSISTENCY_PRICE_TOLERANCE = 0.01
DERIVED_CONSISTENCY_VOLUME_TOLERANCE = 1e-6
BUILD_INTERVALS_SCRIPT = "scripts/data/build_intervals.py"
REPAIR_TIMEOUT_SECONDS = 3600
# 锁 TTL 必须覆盖一次重建子进程的最长执行时间，避免重建过程中锁提前过期。
REPAIR_LOCK_TTL_SECONDS = REPAIR_TIMEOUT_SECONDS + 60
# 全量构建锁 TTL 覆盖一次全量 build 的最坏耗时；进程崩溃后最多 4 小时自动过期，
# 避免永久占锁。
GLOBAL_BUILD_LOCK_TTL_SECONDS = 4 * 3600
# maintenance 拿不到全局锁时的默认等待（秒）：给正在进行的修复留出完成窗口；
# 超时后 fail-closed 跳过当天 lifecycle/verify。worker 不等待（立即延后）。
GLOBAL_BUILD_LOCK_WAIT_SECONDS = 600.0
GLOBAL_BUILD_LOCK_POLL_SECONDS = 1.0
FULL_BUILD_COMMAND = ["python3", BUILD_INTERVALS_SCRIPT]


@dataclass(frozen=True)
class RepairOutcome:
    """一轮按 symbol 加锁后的修复结果。

    - ``repaired``：成功重建、可进入一致性检查/清脏的品种；
    - ``deferred``：本轮未尝试（锁被其它进程占用或 Redis 不可用），保留脏标记；
    - ``failed``：拿到锁但重建子进程失败/异常，保留脏标记待下轮重试。
    """

    repaired: list[str]
    deferred: list[str]
    failed: list[str]


def _redis_connection() -> Any:
    """建立 decode_responses 的 Redis 连接（调用方负责 close）。"""
    import redis

    from futures_trading.common.settings import settings

    return redis.from_url(settings.redis_url, decode_responses=True)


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
        except Exception as exc:  # noqa: BLE001 - 依赖 TTL 过期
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
    """从 dirty key 提取品种（兼容 bytes 客户端）。"""
    text = key.decode() if isinstance(key, bytes) else str(key)
    return text.rsplit(":", 1)[-1]


def _normalize_entry(raw: Mapping[str, Any], key_symbol: str) -> dict[str, Any] | None:
    """规整单条 dirty entry；symbol 缺失时回退到 key 后缀。"""
    entry = dict(raw)
    symbol = str(entry.get("symbol") or key_symbol).strip()
    if not symbol:
        return None
    entry["symbol"] = symbol
    for field in ("late_interval", "late_ts", "created_at"):
        entry.setdefault(field, "")
    return entry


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
                logger.warning("派生脏标记解析失败（跳过 %s）：%s", symbol_key, exc)
                continue
            if not isinstance(payload, list):
                logger.warning("派生脏标记格式异常（跳过 %s，期望 JSON list）", symbol_key)
                continue
            for item in payload:
                if not isinstance(item, dict):
                    continue
                entry = _normalize_entry(item, symbol_key)
                if entry is None:
                    continue
                # 防御历史残留：day 等非派生周期不参与修复（day 由 backfill
                # 提供），只过滤不放回写，保留原 key 由 TTS 7 天自然过期。
                late_interval = str(entry.get("late_interval") or "").strip()
                if late_interval and not is_derived_interval(late_interval):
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
    except Exception as exc:  # noqa: BLE001 - Redis 不可用不得影响核心维护
        logger.warning("读取派生脏标记失败（fail-soft，跳过自动重建）：%s", exc)
        return []
    finally:
        if created and connection is not None:
            with contextlib.suppress(Exception):  # 关闭连接失败无需处理
                connection.close()


def dirty_symbols(entries: Iterable[Mapping[str, Any] | str]) -> list[str]:
    """从 dirty entry 提取去重排序后的品种列表（兼容注入旧格式字符串）。"""
    symbols: set[str] = set()
    for entry in entries:
        symbol = entry if isinstance(entry, str) else str(entry.get("symbol") or "")
        symbol = symbol.strip()
        if symbol:
            symbols.add(symbol)
    return sorted(symbols)


def group_dirty_entries(
    entries: Iterable[Mapping[str, Any] | str],
) -> dict[str, list[dict[str, Any]]]:
    """按 symbol 分组 dirty entry；字符串条目规整为仅含 symbol 的最小结构。

    maintenance 与 repair_worker 共用，避免各自实现一份分组逻辑。没有
    symbol 的条目丢弃（读取服务已做兜底）。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        item = {"symbol": entry} if isinstance(entry, str) else dict(entry)
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            continue
        item["symbol"] = symbol
        grouped.setdefault(symbol, []).append(item)
    return grouped


def _run_command(cmd: list[str]) -> bool:
    """执行修复子进程（默认 runner；单测可注入替身）。"""
    logger.info("执行: %s", " ".join(cmd))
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
        logger.info("  %s", line)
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
) -> RepairOutcome:
    """逐 symbol 加锁后，用 dirty entry 最早日期做 ``--replace-start`` 修复。

    - 先获取全局构建锁（一次调用只取一次），拿不到 → 全部 ``deferred``；
    - per-symbol 锁被其它进程占用 → 放入 ``deferred``，本轮不重建；
    - 拿到锁但没有有效 late_ts、无法推导修复下界 → 放入 ``failed``，保留
      脏标记（绝不猜全量 ``--replace``）；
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
    ordered_set.update(
        str(symbol).strip() for symbol in (symbols or []) if str(symbol).strip()
    )
    ordered = sorted(ordered_set)
    if not ordered:
        logger.info("derived_repair=SKIP（无脏标记）")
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
            logger.info(
                "获取派生修复锁失败（全局构建锁被占用/不可用，fail-soft，"
                "本轮延后 %d 品种：%s）",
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
            logger.info(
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
                failed=sorted(set(targets)),
            )
        logger.info(
            "derived_repair=OK（%d 品种：%s，replace-start=%s）"
            "——等待内容门禁通过后清标记",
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
            logger.info(
                "derived_repair=DEFERRED（%d 品种：%s）——锁被占用，下轮重试",
                len(deferred),
                ",".join(sorted(deferred)),
            )
        return RepairOutcome(
            repaired=repairable,
            deferred=sorted(deferred),
            failed=sorted(missing_days),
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
            logger.error(
                "全局构建锁不可用，无法安全执行全量 build（fail-closed）：%s", exc
            )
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
        if isinstance(entry, Mapping) and is_derived_interval(entry.get("late_interval"))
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
                logger.info(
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


def _symbol_consistency_issues(
    symbol: str,
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None],
) -> list[str]:
    """单品种派生内容一致性：只比较指定日**最后桶**的 OHLC/volume。

    成本可控：仅读 1m 与各派生周期文件，取当日最后一行与同桶 1m 聚合比较。
    派生文件不存在/为空/当日无数据跳过（停更品种与完整性门禁同口径）；
    1m 当日无数据则整体跳过（无法验证）；派生有当日行但 1m 无对应桶视为
    不一致（fail-closed，不能因缺对照数据静默放行）。
    """
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        return []
    df1 = loader(symbol, "1m")
    if df1 is None or df1.empty or "ts" not in df1.columns:
        return []
    ts1 = pd.to_datetime(df1["ts"])
    one_mask = ts1.dt.normalize() == pd.Timestamp(day)
    if not bool(one_mask.any()):
        return []
    one_today = df1.loc[one_mask].copy()
    one_today["ts"] = ts1[one_mask].to_numpy()
    one_today = one_today.sort_values("ts", kind="stable")

    issues: list[str] = []
    for interval, minutes in DERIVED_INTERVALS.items():
        frame = loader(symbol, interval)
        if frame is None or frame.empty or "ts" not in frame.columns:
            continue
        interval_ts = pd.to_datetime(frame["ts"])
        mask = interval_ts.dt.normalize() == pd.Timestamp(day)
        if not bool(mask.any()):
            continue
        rows = frame.loc[mask].copy()
        rows["ts"] = interval_ts[mask].to_numpy()
        rows = rows.sort_values("ts", kind="stable")
        last = rows.iloc[-1]
        bucket = pd.Timestamp(last["ts"]).floor(f"{minutes}min")
        window = one_today[
            (one_today["ts"] >= bucket)
            & (one_today["ts"] < bucket + pd.Timedelta(minutes=minutes))
        ]
        if window.empty:
            issues.append(
                f"{symbol}: {interval} 当日最后桶 {bucket:%H:%M} 无对应 1m 数据"
            )
            continue
        expected = {
            "open": float(window.iloc[0]["open"]),
            "high": float(window["high"].max()),
            "low": float(window["low"].min()),
            "close": float(window.iloc[-1]["close"]),
            "volume": float(window["volume"].sum()),
        }
        for field, expected_value in expected.items():
            if field not in rows.columns:
                issues.append(f"{symbol}: {interval} 当日最后桶缺 {field} 列")
                continue
            actual_raw = last[field]
            if pd.isna(actual_raw) or pd.isna(expected_value):
                issues.append(
                    f"{symbol}: {interval} 最后桶 {bucket:%H:%M} {field} 为空"
                    "（派生或 1m 聚合缺值）"
                )
                continue
            actual = float(actual_raw)
            tolerance = (
                DERIVED_CONSISTENCY_VOLUME_TOLERANCE
                if field == "volume"
                else DERIVED_CONSISTENCY_PRICE_TOLERANCE
            )
            if abs(actual - expected_value) > tolerance + 1e-9:
                issues.append(
                    f"{symbol}: {interval} 最后桶 {bucket:%H:%M} {field} 不一致"
                    f"（派生={actual:.4f} 1m={expected_value:.4f} 容差={tolerance}）"
                )
    return issues


def consistency_issues(
    symbols: Iterable[str],
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """全部给定品种在指定日最后桶的派生内容问题（空 = 一致）。"""
    problems: list[str] = []
    for symbol in symbols:
        try:
            problems.extend(_symbol_consistency_issues(symbol, day, loader))
        except Exception as exc:  # noqa: BLE001 - 单品种坏文件不能拖垮整轮检查
            problems.append(f"{symbol}: 派生内容一致性检查异常 {exc}")
    return problems


def consistency_ok(
    symbols: Iterable[str],
    day: date,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> bool:
    """指定日最后桶派生内容是否全部一致；检查异常按 fail-closed 返回 False。"""
    try:
        return not consistency_issues(symbols, day, loader=loader)
    except Exception as exc:  # noqa: BLE001 - 检查本身异常也必须 fail-closed
        logger.error("consistency=FAIL 检查异常：%s", exc)
        return False


def parse_late_day(entry: Mapping[str, Any]) -> date | None:
    """解析 entry 的 late_ts 所属自然日；缺失/损坏返回 None。"""
    raw = entry.get("late_ts")
    if isinstance(raw, datetime):
        return raw.date()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw)).date()
    except ValueError:
        return None


def entry_days(entries: Iterable[Mapping[str, Any]], today: date) -> list[date]:
    """需要做一致性检查的日期：entry late_ts 所属日 + 今天（去重排序）。"""
    days = {today}
    for entry in entries:
        parsed = parse_late_day(entry)
        if parsed is not None:
            days.add(parsed)
    return sorted(days)


def dirty_start_days(entries: Iterable[Mapping[str, Any]]) -> dict[str, date]:
    """按 symbol 汇总 dirty entry 的最早 late_ts 所属日（缺失/损坏的条目忽略）。

    ``repair_symbols`` 用该日期作为 ``--replace-start`` 的下界：只有迟到
    1m 影响范围内的派生行才允许被 1m 聚合覆盖，更早的健康历史原样保留。
    """
    days: dict[str, date] = {}
    for entry in entries:
        symbol = str(entry.get("symbol") or "").strip()
        parsed = parse_late_day(entry)
        if not symbol or parsed is None:
            continue
        current = days.get(symbol)
        if current is None or parsed < current:
            days[symbol] = parsed
    return days
