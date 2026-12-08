"""canonical bar 仲裁（CTP-B，2026-11-22）。

边界（``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」、``docs/features/inventory.md`` §8.8）：

- 输入只有两个**源频道**的候选：``md.bar.ctp.{symbol}``（md_gateway）
  与 ``md.bar.tq.{symbol}``（tq_stream）；本模块不做 IO，只做纯仲裁，
  canonical ``md.bar.{symbol}`` 的唯一发布者仍是 tq_stream；
- 同一 ``(symbol, interval, ts)`` 只能有一个 source（``ctp`` 或 ``tq``）：
  CTP final 优先；CTP 在收盘后 ``grace_seconds``（默认 5s）内未到才回退
  TQ final；两者都未到就不出 final（forming 由调用方直通展示）；
- 宽限从**桶的真实收盘时刻**（``bucket_final_at``，含午休/夜盘/day）起算，
  不是从 final 到达时刻起算；已超过宽限才到达的 TQ final 立即发布；
- 已 canonical 的 ts 永不回改：迟到源只发 ``BAR_LATE_SOURCE_DROPPED``；
  同 ts 不同源且值不同另发 ``md.bar.final_conflict``（保留首个）；
- ``partial`` / ``provisional`` / ``final != True`` 一律不参与仲裁（不落盘、
  不驱动策略）；ts 必须是 naive 北京时间，带时区偏移的候选 fail-closed
  拒绝并只发一次 ``BAR_CANONICAL_REJECTED``（不猜测/不时区转换）；
- CTP 候选必须带合法 ``account_id``、非空 ``contract``，且是当前主力或
  执行引用合约（``eligible`` 回调 / payload ``canonical_eligible``）；
  多账号同 ts 采用**首到者胜**并记事件，canonical 不会跨账号拼接字段；
- **仿真行情不得进入正式历史**：CTP 候选必须显式声明
  ``environment="LIVE"``、``simulated=false`` 且 ``canonical_eligible=true``；
  SIM/UNKNOWN、``simulated=true``、缺失/非 true 的 eligibility 一律拒绝
  （即使自报 eligible 也以环境为准，fail-closed）。拒绝只影响该 CTP 候选，
  源频道仍可被测试/验收消费，TQ 宽限回退不受影响；
- 本模块不实现「落盘」：调用方按 ``CanonicalBar.source`` 写 Parquet，
  ``skip_existing=True`` 保证不覆盖已有 1m；旧文件缺 source 按 legacy 读。

线程模型：与 tq_stream 同步主循环同线程，无锁；``on_*``/``flush_due``
均可单测（注入 ``now``）。
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from ....common.account_environment import ENVIRONMENT_LIVE, normalize_environment
from ....common.market_data_dto import Bar
from .bar_aggregation import bucket_final_at, interval_name
from .parquet_store import payload_to_bar

logger = logging.getLogger(__name__)

# 频道契约（CTP-B）：源频道只由各自写者发布，canonical 由 tq_stream 唯一发布
CANONICAL_CHANNEL_PREFIX = "md.bar"
TQ_SOURCE_CHANNEL_PREFIX = "md.bar.tq"
CTP_SOURCE_CHANNEL_PREFIX = "md.bar.ctp"
# 收盘后等待 CTP final 的宽限；day 同口径，仍在 D-82-3 ≤30s 预算内
CTP_BAR_GRACE_SECONDS = 5.0
# 观测频道：迟到源丢弃 / 同 ts 冲突 / 候选被拒
BAR_LATE_SOURCE_DROPPED = "md.bar.late_source_dropped"
BAR_FINAL_CONFLICT = "md.bar.final_conflict"
BAR_CANONICAL_REJECTED = "md.bar.canonical_rejected"
# 已 finalized ts 的保留上限：足够覆盖 86 品种 × 多周期的一次重连重放窗口
_MAX_TRACKED_FINALIZED = 8192
_FINAL_VALUE_FIELDS = ("open", "high", "low", "close", "volume", "open_interest")


def _is_final_payload(payload: object) -> bool:
    """payload 是否是定稿 final 候选（provisional/partial 不算）。"""
    return (
        isinstance(payload, dict)
        and payload.get("final") is True
        and payload.get("provisional") is not True
        and payload.get("partial") is not True
    )


def _is_tz_aware_ts(value: object) -> bool:
    """ts 是否带时区偏移（``+08:00`` / ``Z`` 等）。

    项目全链路统一 naive 北京时间；带偏移的 ts 不能与 ``datetime.now()``
    或 session 表直接比较，必须 fail-closed 拒绝而不是猜测。
    """
    if isinstance(value, datetime):
        return value.tzinfo is not None
    try:
        return datetime.fromisoformat(str(value)).tzinfo is not None
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class CanonicalBar:
    """仲裁产出的 canonical final（单 source，可直接发布与落盘）。"""

    bar: Bar
    source: str
    interval: str
    account_id: int | None
    contract: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class _Candidate:
    """内部候选：在 CanonicalBar 之上带收盘时刻与值签名。"""

    bar: Bar
    source: str
    interval: str
    account_id: int | None
    contract: str
    payload: dict[str, Any]
    close_at: datetime
    values: tuple[str, ...]

    def as_canonical(self) -> CanonicalBar:
        return CanonicalBar(
            bar=self.bar,
            source=self.source,
            interval=self.interval,
            account_id=self.account_id,
            contract=self.contract,
            payload=self.payload,
        )


@dataclass
class _Pending:
    """等待宽限的 TQ final（CTP 到达即决策，不会长期停留在此）。"""

    deadline: datetime
    tq: _Candidate


class CanonicalBarArbiter:
    """CTP/TQ 源 bar → canonical 单源 final 的仲裁状态机。"""

    def __init__(
        self,
        *,
        grace_seconds: float = CTP_BAR_GRACE_SECONDS,
        eligible: Callable[[str, str, int], bool] | None = None,
        emit: Callable[[str, dict[str, Any]], None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._grace = timedelta(seconds=max(0.0, float(grace_seconds)))
        self._eligible = eligible
        self._emit = emit
        self._now = now or datetime.now
        self._pending: dict[tuple[str, int, datetime], _Pending] = {}
        self._finalized: OrderedDict[tuple[str, int, datetime], _Candidate] = OrderedDict()

    # ---- 输入 ----

    def on_tq_final(
        self, payload: dict[str, Any], *, now: datetime | None = None
    ) -> list[CanonicalBar]:
        """TQ 源 final 候选：宽限内等 CTP，超时回退 TQ。"""
        moment = now or self._now()
        if _is_final_payload(payload) and _is_tz_aware_ts(payload.get("ts")):
            # 带偏移 ts 无法与 naive 北京时段比较：fail-closed，只发一次拒绝事件
            self._reject(
                str(payload.get("symbol") or ""),
                payload.get("interval_minutes"),
                payload.get("ts"),
                "tz_aware_ts",
                moment,
                source="tq",
            )
            return []
        candidate = self._parse(payload, "tq")
        if candidate is None:
            return []
        key = self._key(candidate)
        kept = self._finalized.get(key)
        if kept is not None:
            self._drop_late(key, kept, candidate, moment)
            return []
        pending = self._pending.get(key)
        if pending is None:
            pending = _Pending(
                deadline=candidate.close_at + self._grace, tq=candidate
            )
            self._pending[key] = pending
        else:
            pending.tq = candidate
        if moment >= pending.deadline:
            return self._decide(key, pending.tq, None, moment)
        return []

    def on_ctp_bar(
        self, payload: dict[str, Any], *, now: datetime | None = None
    ) -> list[CanonicalBar]:
        """CTP 源 bar：只接受定稿 final + 合法账号/引用合约，到达即决策。"""
        moment = now or self._now()
        symbol = str(payload.get("symbol") or "")
        interval_minutes = payload.get("interval_minutes")
        ts = payload.get("ts")
        account_id = payload.get("account_id")
        if str(payload.get("source") or "") != "ctp":
            self._reject(
                symbol, interval_minutes, ts, "source_not_ctp", moment, account_id=account_id
            )
            return []
        if (
            isinstance(account_id, bool)
            or not isinstance(account_id, int)
            or account_id <= 0
        ):
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "account_id_invalid",
                moment,
                account_id=account_id,
            )
            return []
        if _is_final_payload(payload) and _is_tz_aware_ts(ts):
            # 带偏移 ts 无法与 naive 北京时段比较：fail-closed，只发一次拒绝事件
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "tz_aware_ts",
                moment,
                account_id=account_id,
            )
            return []
        candidate = self._parse(payload, "ctp")
        if candidate is None:
            # forming/partial/非 final：只留源频道，不进 canonical（不告警）
            return []
        if not candidate.contract:
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "contract_missing",
                moment,
                account_id=account_id,
            )
            return []
        # 环境/仿真标记先于 eligibility：即使自报 eligible=true，SIM/UNKNOWN
        # 也不能成为生产 canonical（仿真行情只允许测试/调试）。
        if payload.get("simulated") is True:
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "simulated_not_canonical",
                moment,
                account_id=account_id,
                contract=candidate.contract,
            )
            return []
        if normalize_environment(payload.get("environment")) != ENVIRONMENT_LIVE:
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "environment_not_live",
                moment,
                account_id=account_id,
                contract=candidate.contract,
            )
            return []
        if payload.get("canonical_eligible") is not True:
            # 缺失也拒绝：旧版/伪造 payload 不得按旧行为静默进入 canonical
            self._reject(
                symbol,
                interval_minutes,
                ts,
                (
                    "canonical_eligible_false"
                    if payload.get("canonical_eligible") is False
                    else "canonical_eligible_invalid"
                ),
                moment,
                account_id=account_id,
                contract=candidate.contract,
            )
            return []
        if self._eligible is not None and not self._eligible(
            candidate.bar.symbol, candidate.contract, account_id
        ):
            self._reject(
                symbol,
                interval_minutes,
                ts,
                "contract_not_referenced",
                moment,
                account_id=account_id,
                contract=candidate.contract,
            )
            return []
        key = self._key(candidate)
        kept = self._finalized.get(key)
        if kept is not None:
            self._drop_late(key, kept, candidate, moment)
            return []
        # 宽限内的 TQ 候选等待被 CTP 取代；CTP 到达即决策，pending 不会再留 CTP。
        pending = self._pending.pop(key, None)
        return self._decide(
            key, candidate, pending.tq if pending is not None else None, moment
        )

    def flush_due(self, now: datetime | None = None) -> list[CanonicalBar]:
        """宽限到期仍无 CTP 的 TQ 候选 → canonical（TQ 回退）。"""
        moment = now or self._now()
        published: list[CanonicalBar] = []
        for key, pending in list(self._pending.items()):
            if moment < pending.deadline:
                continue
            published.extend(self._decide(key, pending.tq, None, moment))
        return published

    # ---- 观测 ----

    def pending_count(self) -> int:
        return len(self._pending)

    def finalized_count(self) -> int:
        return len(self._finalized)

    # ---- 内部 ----

    @staticmethod
    def _key(candidate: _Candidate) -> tuple[str, int, datetime]:
        return (
            candidate.bar.symbol,
            candidate.bar.interval_minutes,
            candidate.bar.ts,
        )

    def _parse(
        self, payload: dict[str, Any], source: str
    ) -> _Candidate | None:
        """payload → 候选；非定稿/字段非法返回 None（fail-closed 不猜）。"""
        if not isinstance(payload, dict):
            return None
        if payload.get("final") is not True:
            return None
        if payload.get("provisional") is True or payload.get("partial") is True:
            return None
        try:
            symbol = str(payload["symbol"])
            minutes = int(payload["interval_minutes"])
            ts = datetime.fromisoformat(str(payload["ts"]))
        except (KeyError, TypeError, ValueError):
            return None
        if ts.tzinfo is not None:
            # 统一 naive 北京时间（容器 TZ=Asia/Shanghai）；带偏移数据不可比较
            return None
        if not symbol or minutes <= 0:
            return None
        bar = payload_to_bar(payload)
        if bar is None:
            return None
        contract = str(payload.get("contract") or "")
        bar = replace(bar, contract=contract, final=True)
        try:
            close_at = bucket_final_at(symbol, ts, minutes)
        except Exception as exc:  # noqa: BLE001 - 交易日历不可用不能拖垮仲裁/行情
            logger.warning(
                "canonical 仲裁取桶收盘失败（%s），按自然周期回退：%s",
                symbol,
                str(exc)[:120],
            )
            close_at = None
        if close_at is None:
            close_at = ts + timedelta(minutes=minutes)
        account_id = payload.get("account_id")
        if source == "tq":
            account_id = None
        return _Candidate(
            bar=bar,
            source=source,
            interval=interval_name(minutes),
            account_id=account_id if isinstance(account_id, int) else None,
            contract=contract,
            payload=dict(payload),
            close_at=close_at,
            values=tuple(str(payload.get(field, "")) for field in _FINAL_VALUE_FIELDS),
        )

    def _decide(
        self,
        key: tuple[str, int, datetime],
        candidate: _Candidate,
        other: _Candidate | None,
        moment: datetime,
    ) -> list[CanonicalBar]:
        """发布候选并记为 canonical；``other`` 是宽限内被取代的另一源候选。"""
        self._pending.pop(key, None)
        if other is not None and candidate.values != other.values:
            self._emit_event(
                BAR_FINAL_CONFLICT,
                {
                    "event": "BAR_FINAL_CONFLICT",
                    "symbol": candidate.bar.symbol,
                    "interval": candidate.interval,
                    "ts": candidate.bar.ts.isoformat(),
                    "action": "keep_first",
                    "kept_source": candidate.source,
                    "kept_account_id": candidate.account_id,
                    "dropped_source": other.source,
                    "detected_at": moment.isoformat(),
                },
            )
        self._finalized[key] = candidate
        while len(self._finalized) > _MAX_TRACKED_FINALIZED:
            self._finalized.popitem(last=False)
        return [candidate.as_canonical()]

    def _drop_late(
        self,
        key: tuple[str, int, datetime],
        kept: _Candidate,
        candidate: _Candidate,
        moment: datetime,
    ) -> None:
        """同 ts 已 canonical：迟到源不回改/不重发，只发观测事件。"""
        if kept.source == candidate.source and kept.values == candidate.values:
            # 同源同值重复（override/重放）：静默，不刷屏
            return
        symbol, _minutes, ts = key
        self._emit_event(
            BAR_LATE_SOURCE_DROPPED,
            {
                "event": "BAR_LATE_SOURCE_DROPPED",
                "symbol": symbol,
                "interval": candidate.interval,
                "ts": ts.isoformat(),
                "reason": "canonical_finalized",
                "kept_source": kept.source,
                "kept_account_id": kept.account_id,
                "late_source": candidate.source,
                "late_account_id": candidate.account_id,
                "detected_at": moment.isoformat(),
            },
        )
        if kept.values != candidate.values:
            self._emit_event(
                BAR_FINAL_CONFLICT,
                {
                    "event": "BAR_FINAL_CONFLICT",
                    "symbol": symbol,
                    "interval": candidate.interval,
                    "ts": ts.isoformat(),
                    "action": "keep_first",
                    "kept_source": kept.source,
                    "late_source": candidate.source,
                    "kept": dict(zip(_FINAL_VALUE_FIELDS, kept.values, strict=True)),
                    "late": dict(zip(_FINAL_VALUE_FIELDS, candidate.values, strict=True)),
                    "detected_at": moment.isoformat(),
                },
            )

    def _reject(
        self,
        symbol: str,
        interval_minutes: object,
        ts: object,
        reason: str,
        moment: datetime,
        *,
        account_id: object = None,
        contract: str | None = None,
        source: str = "ctp",
    ) -> None:
        self._emit_event(
            BAR_CANONICAL_REJECTED,
            {
                "event": "BAR_CANONICAL_REJECTED",
                "symbol": symbol,
                "interval": (
                    interval_name(int(interval_minutes))
                    if isinstance(interval_minutes, int) and interval_minutes > 0
                    else str(interval_minutes)
                ),
                "ts": str(ts),
                "source": source,
                "reason": reason,
                "account_id": account_id,
                "contract": contract,
                "detected_at": moment.isoformat(),
            },
        )

    def _emit_event(self, channel: str, payload: dict[str, Any]) -> None:
        if self._emit is None:
            return
        try:
            self._emit(channel, payload)
        except Exception as exc:  # noqa: BLE001 - 观测失败不得影响仲裁/行情链路
            logger.warning("canonical 仲裁事件发布失败 %s: %s", channel, str(exc)[:120])


__all__ = [
    "BAR_CANONICAL_REJECTED",
    "BAR_FINAL_CONFLICT",
    "BAR_LATE_SOURCE_DROPPED",
    "CANONICAL_CHANNEL_PREFIX",
    "CTP_BAR_GRACE_SECONDS",
    "CTP_SOURCE_CHANNEL_PREFIX",
    "TQ_SOURCE_CHANNEL_PREFIX",
    "CanonicalBar",
    "CanonicalBarArbiter",
]
