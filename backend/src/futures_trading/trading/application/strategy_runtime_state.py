"""策略运行时当前态 Redis 缓存（B8-C3 设计 §8.2）。

- 只作当前态缓存，**任何交易判定不得只读 Redis**；DB 仍是权威；
- key 统一 ``{redis_key_prefix}:strategy:runtime:<instance_id>[:symbol:<symbol>]``；
  运行态/品种 hash TTL 90s（supervisor 心跳刷新），seq 键无 TTL（实例停止/删除时 DEL）；
- Redis 丢失时状态 API 回源 DB 并返回 ``source=db``；supervisor 下一次 flush
  自动回填，不产生交易事件。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast

import redis.asyncio as redis

from ...common.settings import settings
from .strategy_live_runtime import LiveRuntimeSnapshot, SymbolStateSnapshot

logger = logging.getLogger(__name__)

RUNTIME_STATE_SCHEMA_VERSION = 1
# 设计 §8.2：运行态/品种快照 TTL 90s（supervisor 每 5~10s flush 刷新）。
RUNTIME_STATE_TTL_SECONDS = 90


def runtime_key(instance_id: str) -> str:
    return f"{settings.redis_key_prefix}:strategy:runtime:{instance_id}"


def symbol_key(instance_id: str, symbol: str) -> str:
    return f"{settings.redis_key_prefix}:strategy:runtime:{instance_id}:symbol:{symbol}"


def seq_key(instance_id: str) -> str:
    return f"{settings.redis_key_prefix}:strategy:runtime:{instance_id}:seq"


def _client() -> redis.Redis:
    return redis.from_url(settings.redis_url, decode_responses=True)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.isoformat()
    return value.isoformat()


def _fmt(value: object) -> str | None:
    return None if value is None else str(value)


def symbols_payload(
    snapshot: LiveRuntimeSnapshot,
    *,
    symbols: Sequence[str],
    rule_ids: Sequence[str],
    account_id: int | None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """把运行时快照投影成与 ``GET .../state`` 同结构的每品种 payload。

    未声明字段保持 ``None`` 并在 ``declared`` 中标记 ``false``（INV-OBS-05），
    不做 0/空串填充。
    """
    stamp = _iso(now or datetime.now())
    state_map: dict[tuple[str, str], SymbolStateSnapshot] = {
        (item.symbol, item.rule_id): item for item in snapshot.states
    }
    ownership_map = {item.symbol: item for item in snapshot.ownership}
    result: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        rules: dict[str, Any] = {}
        declared: dict[str, bool] = {}
        updated_values: list[str] = []
        last_bars: dict[str, Any] = {}
        data_gap = False
        for rule_id in rule_ids:
            state = state_map.get((symbol, rule_id))
            entry = {
                "machine_state": state.machine_state if state is not None else None,
                "phase": state.phase if state is not None else None,
                "reason": state.reason if state is not None else None,
                "error_state": (
                    state.error_state if state is not None else "NORMAL"
                ),
                "data_gap": bool(state.data_gap) if state is not None else False,
                "last_bars": (
                    {str(k): _iso(v) for k, v in state.last_bars.items()}
                    if state is not None
                    else {}
                ),
                "last_event_seq": snapshot.last_event_seq,
                "updated_at": stamp if state is not None else None,
            }
            for field in ("machine_state", "phase", "reason"):
                if entry[field] is None:
                    declared[f"{rule_id}.{field}"] = False
            rules[rule_id] = entry
            if state is not None:
                data_gap = data_gap or bool(state.data_gap)
                if stamp is not None:
                    updated_values.append(stamp)
                for timeframe, bar_ts in state.last_bars.items():
                    last_bars.setdefault(str(timeframe), _iso(bar_ts))
        ownership = ownership_map.get(symbol)
        ownership_payload: dict[str, Any] | None = None
        position_payload: dict[str, Any] | None = None
        if ownership is not None:
            ownership_payload = {
                "account_id": account_id,
                "symbol": ownership.symbol,
                "contract": ownership.contract,
                "rule_id": ownership.rule_id,
                "direction": ownership.direction,
                "opened_qty": _fmt(ownership.opened_qty),
                "remaining_qty": _fmt(ownership.remaining_qty),
                "acquired_at": _iso(ownership.acquired_at),
                "release_reason": None,
            }
            position_payload = {
                "contract": ownership.contract,
                "direction": ownership.direction,
                "quantity": _fmt(ownership.remaining_qty),
                "rule_id": ownership.rule_id,
            }
            if stamp is not None:
                updated_values.append(stamp)
        item: dict[str, Any] = {
            "ownership": ownership_payload,
            "position": position_payload,
            "data_gap": data_gap,
            "last_bars": last_bars,
            "rules": rules,
            "declared": declared,
            "updated_at": max(updated_values) if updated_values else None,
        }
        # 单规则品种额外给顶层 phase/reason（与 DB 状态 API 同口径）。
        if len(rules) == 1:
            only_rule = next(iter(rules.values()))
            item["phase"] = only_rule["phase"]
            item["reason"] = only_rule["reason"]
        result[symbol] = item
    return result


async def write_runtime_state(
    *,
    instance_id: str,
    status: str,
    runtime_kind: str,
    plan_source: str | None,
    last_event_seq: int,
    account_id: int | None,
    last_error: str | None,
    symbols: Mapping[str, Mapping[str, Any]],
    heartbeat_at: datetime | None = None,
) -> None:
    """刷新实例运行态与每品种当前态；Redis 异常不阻断交易调用方。"""
    client = _client()
    try:
        pipe = client.pipeline()
        runtime_payload = {
            "schema_version": str(RUNTIME_STATE_SCHEMA_VERSION),
            "status": status,
            "runtime_kind": runtime_kind,
            "plan_source": plan_source or "",
            "last_event_seq": str(int(last_event_seq)),
            "heartbeat_at": _iso(heartbeat_at or datetime.now()) or "",
            "last_error": last_error or "",
            "account_id": "" if account_id is None else str(account_id),
            "symbols": json.dumps(sorted(symbols), ensure_ascii=False),
        }
        pipe.hset(runtime_key(instance_id), mapping=cast(Any, runtime_payload))
        pipe.expire(runtime_key(instance_id), RUNTIME_STATE_TTL_SECONDS)
        for symbol, payload in symbols.items():
            key = symbol_key(instance_id, symbol)
            pipe.hset(
                key,
                mapping=cast(
                    Any,
                    {
                        "payload": json.dumps(
                            payload, ensure_ascii=False, default=str
                        ),
                        "updated_at": _iso(heartbeat_at or datetime.now()) or "",
                    },
                ),
            )
            pipe.expire(key, RUNTIME_STATE_TTL_SECONDS)
        pipe.set(seq_key(instance_id), int(last_event_seq))
        await pipe.execute()
    except Exception as exc:  # noqa: BLE001 - 缓存失败不得拖垮策略实例
        logger.warning("写策略运行态 Redis 失败 instance=%s: %s", instance_id, exc)
    finally:
        await client.aclose()


async def read_runtime_state(instance_id: str) -> dict[str, Any] | None:
    """读 Redis 当前态；miss/损坏/Redis 异常返回 None（调用方回源 DB）。"""
    client = _client()
    try:
        raw = await client.hgetall(runtime_key(instance_id))
        if not raw:
            return None
        if int(raw.get("schema_version") or 0) != RUNTIME_STATE_SCHEMA_VERSION:
            return None
        raw_symbols = json.loads(raw.get("symbols") or "[]")
        if not isinstance(raw_symbols, list):
            return None
        symbols: dict[str, Any] = {}
        for symbol in raw_symbols:
            payload = await client.hget(symbol_key(instance_id, str(symbol)), "payload")
            if not payload:
                continue
            item = json.loads(payload)
            if isinstance(item, dict):
                symbols[str(symbol)] = item
        account_raw = raw.get("account_id")
        return {
            "schema_version": RUNTIME_STATE_SCHEMA_VERSION,
            "status": raw.get("status"),
            "runtime_kind": raw.get("runtime_kind"),
            "plan_source": raw.get("plan_source") or None,
            "last_event_seq": int(raw.get("last_event_seq") or 0),
            "heartbeat_at": raw.get("heartbeat_at") or None,
            "last_error": raw.get("last_error") or None,
            "account_id": int(account_raw) if account_raw else None,
            "symbols": symbols,
        }
    except Exception as exc:  # noqa: BLE001 - 缓存不可用回源 DB
        logger.warning("读策略运行态 Redis 失败 instance=%s: %s", instance_id, exc)
        return None
    finally:
        await client.aclose()


async def delete_runtime_state(instance_id: str) -> None:
    """实例停止/删除时清理全部 key（幂等，失败只告警）。"""
    client = _client()
    try:
        raw = await client.hgetall(runtime_key(instance_id))
        keys = [
            runtime_key(instance_id),
            seq_key(instance_id),
        ]
        if raw:
            try:
                for symbol in json.loads(raw.get("symbols") or "[]"):
                    keys.append(symbol_key(instance_id, str(symbol)))
            except (TypeError, ValueError):
                pass
        await client.delete(*keys)
    except Exception as exc:  # noqa: BLE001 - 清理失败下次停止/删除再试
        logger.warning("删除策略运行态 Redis 失败 instance=%s: %s", instance_id, exc)
    finally:
        await client.aclose()


__all__ = [
    "RUNTIME_STATE_SCHEMA_VERSION",
    "RUNTIME_STATE_TTL_SECONDS",
    "delete_runtime_state",
    "read_runtime_state",
    "runtime_key",
    "seq_key",
    "symbol_key",
    "symbols_payload",
    "write_runtime_state",
]
