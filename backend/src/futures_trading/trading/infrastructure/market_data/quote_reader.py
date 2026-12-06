"""F80-B 统一行情快照读取：按环境/用途选源，禁止跨源字段拼接。

口径（docs/features/inventory.md §8.8）：

- SIM/研究：TQ ``{prefix}:md:last:{symbol}``（品种级，payload 内 contract 做合约确认）；
- LIVE：只读当前 active 账号的 CTP
  ``{prefix}:md:ctp:last:{account_id}:{contract}``；
- LIVE 缺失/过期/合约不匹配一律 ``quote_unavailable``，绝不回退 TQ/日线/旧价
  （INV-80-5/6）；TQ 在 LIVE 只允许显式 RESEARCH，或“无 active 账号”的展示兜底；
- 一份快照的价格、时间、昨结算、盘口、合约必须同源（INV-80-4），reader 不做字段级合并；
- 收盘后：最近一段 session 已结束且无新 tick 时，最后一份 TQ/CTP 快照质量置为
  ``closed``（可展示、不可执行），不再按 age 判 stale/unavailable；盘中超时仍按
  原时效规则处理。

本模块位于 infrastructure：应用/进程只能经 ``QuoteSnapshotReader`` 读快照
（INV-80-3）；``select_quote`` 是无 I/O 的纯函数，供单测直接覆盖选源规则。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, cast

from ....common.beijing_time import to_cst
from ....common.settings import settings
from ..bar_aggregation import trading_segments

logger = logging.getLogger(__name__)

SOURCE_TQ = "tq"
SOURCE_CTP = "ctp"

ENVIRONMENT_LIVE = "LIVE"
ENVIRONMENT_SIM = "SIM"

# 执行时效沿用 R-10/保护单既有 120s；展示 60s 内为实时，600s 内可展示但非实时。
DEFAULT_EXECUTION_MAX_AGE_SECONDS = 120.0
DEFAULT_DISPLAY_MAX_AGE_SECONDS = 60.0
DEFAULT_STALE_MAX_AGE_SECONDS = 600.0
# SIM 的 TQ 落后超过该秒数才整体切 CTP（带滞回，避免两源抖动）。
DEFAULT_SIM_SWITCH_LAG_SECONDS = 5.0
# 行情时间超前 now 的容差（防时钟漂移；超过即视为非法快照）。
FUTURE_TOLERANCE_SECONDS = 5.0
# 收盘判定回溯窗口：覆盖周末与长假后，仍能定位“最近一个已结束 session”。
CLOSED_SESSION_LOOKBACK_DAYS = 14
_MAX_DEPTH_LEVELS = 5


class QuotePurpose(StrEnum):
    """行情读取用途。执行用途永不允许 LIVE 选 TQ。"""

    EXECUTION = "EXECUTION"
    DISPLAY = "DISPLAY"
    RESEARCH = "RESEARCH"


class QuoteQuality(StrEnum):
    """快照质量（响应一等字段，不是调试信息）。

    ``closed`` = 收盘后保留的最后一份同源快照：可展示（available=True）但
    executable=False；盘中超时不会得到该质量，仍按 stale/unavailable 处理。
    """

    EXECUTABLE = "executable"
    SIM_EXECUTABLE = "sim_executable"
    DISPLAY_ONLY = "display_only"
    RESEARCH_ONLY = "research_only"
    CLOSED = "closed"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class QuoteUnavailableReason(StrEnum):
    """``quote_unavailable`` 原因码（见设计 §7.4）。"""

    NO_ACTIVE_ACCOUNT = "NO_ACTIVE_ACCOUNT"
    CTP_SESSION_UNAVAILABLE = "CTP_SESSION_UNAVAILABLE"
    CTP_SESSION_NOT_READY = "CTP_SESSION_NOT_READY"
    CTP_NOT_SUBSCRIBED = "CTP_NOT_SUBSCRIBED"
    CTP_NO_TICK = "CTP_NO_TICK"
    CTP_PERMISSION_DENIED = "CTP_PERMISSION_DENIED"
    CTP_STALE = "CTP_STALE"
    MARKET_CLOSED = "MARKET_CLOSED"
    CONTRACT_MISMATCH = "CONTRACT_MISMATCH"
    INVALID_PAYLOAD = "INVALID_PAYLOAD"
    REDIS_UNAVAILABLE = "REDIS_UNAVAILABLE"
    TQ_NO_SNAPSHOT = "TQ_NO_SNAPSHOT"
    TQ_STALE = "TQ_STALE"
    PRE_SETTLEMENT_MISSING = "PRE_SETTLEMENT_MISSING"
    DEPTH_UNAVAILABLE = "DEPTH_UNAVAILABLE"


# F80-C1：capability 状态 → quote_unavailable 原因码（§7.4/§8.4）。
# 没有 capability 记录时不改变 B 批既有原因（CTP_NO_TICK），避免把“未探测”
# 误报成“无权限/未订阅”。
_CAPABILITY_REASONS: dict[str, QuoteUnavailableReason] = {
    "verified": QuoteUnavailableReason.CTP_NO_TICK,
    "no_tick": QuoteUnavailableReason.CTP_NO_TICK,
    "market_closed": QuoteUnavailableReason.MARKET_CLOSED,
    "denied": QuoteUnavailableReason.CTP_PERMISSION_DENIED,
    "session_down": QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE,
}


def normalize_contract(value: object) -> str:
    """统一合约键：去掉交易所前缀（``SHFE.rb2701`` → ``rb2701``）。"""
    text = str(value or "").strip()
    return text.split(".")[-1] if "." in text else text


def _decimal(value: object) -> Decimal | None:
    """宽松解析数值；缺失/非法/非有限一律 None（不得按 0 兜底）。"""
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _positive_decimal(value: object) -> Decimal | None:
    parsed = _decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def _plain(value: Decimal | None) -> str | None:
    """Decimal → 字符串（保持数值精度，不去尾零）。"""
    return None if value is None else str(value)


def _parse_ts(value: object) -> datetime | None:
    """解析行情时间；aware 时间转容器本地时区后去 tz（禁止自行 +8）。"""
    if isinstance(value, datetime):
        ts = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            ts = datetime.fromisoformat(text)
        except ValueError:
            return None
    if ts.tzinfo is not None:
        ts = to_cst(ts).replace(tzinfo=None)
    return ts


def _parse_depth(
    payload: Mapping[str, Any],
) -> tuple[
    tuple[tuple[Decimal, Decimal], ...],
    tuple[tuple[Decimal, Decimal], ...],
    int,
]:
    """解析盘口；只保留有正价格的有效档，档数 = 买卖两侧实际有效档的最小值。"""

    def _side(key: str) -> tuple[tuple[Decimal, Decimal], ...]:
        rows = payload.get(key)
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            return ()
        out: list[tuple[Decimal, Decimal]] = []
        for row in rows:
            if not isinstance(row, Sequence) or len(row) < 2:
                continue
            price = _positive_decimal(row[0])
            volume = _decimal(row[1])
            if price is None or volume is None or volume < 0:
                continue
            out.append((price, volume))
            if len(out) >= _MAX_DEPTH_LEVELS:
                break
        return tuple(out)

    bids = _side("bids")
    asks = _side("asks")
    return bids, asks, min(len(bids), len(asks))


@dataclass(frozen=True)
class QuoteCandidate:
    """一个候选来源的原始快照（payload 为 None 表示该源没有快照）。"""

    source: str
    payload: Mapping[str, Any] | None
    missing_reason: QuoteUnavailableReason | None = None


@dataclass(frozen=True)
class QuoteSnapshot:
    """同源完整的行情快照；不可用时 ``quality=unavailable`` 且价格为 None。

    ``quality=closed`` 是收盘后保留的最后快照：``available=True`` 供展示，
    但 ``executable=False``，保持 last/pre_settlement 供涨跌幅计算。
    """

    account_id: int | None
    environment: str
    symbol: str
    contract: str | None
    ts: datetime | None
    last: Decimal | None
    pre_settlement: Decimal | None = None
    pre_close: Decimal | None = None
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    average_price: Decimal | None = None
    volume: Decimal | None = None
    open_interest: Decimal | None = None
    turnover: Decimal | None = None
    bids: tuple[tuple[Decimal, Decimal], ...] = ()
    asks: tuple[tuple[Decimal, Decimal], ...] = ()
    depth_levels: int = 0
    source: str | None = None
    quality: QuoteQuality = QuoteQuality.UNAVAILABLE
    reason: QuoteUnavailableReason | None = None
    capability: str | None = None
    age_seconds: float | None = None
    # 原始 payload 仅供 trade_gateway 的旧式 Tick/R-10 适配复用；
    # 只有来源/账号校验通过的快照才保留，避免把非法数据带进执行链。
    raw_payload: Mapping[str, Any] | None = field(default=None, repr=False)

    @property
    def available(self) -> bool:
        """是否可展示（closed 也属于可展示的收盘快照）。"""
        return self.quality is not QuoteQuality.UNAVAILABLE

    @property
    def executable(self) -> bool:
        """是否可用于交易执行（LIVE 只认 executable，SIM 认 sim_executable）。"""
        return self.quality in (QuoteQuality.EXECUTABLE, QuoteQuality.SIM_EXECUTABLE)

    def to_payload(self) -> dict[str, Any]:
        """转为 API/旧消费协议兼容的 payload（带 source/quality/environment）。"""
        bids = [[_plain(price), _plain(volume)] for price, volume in self.bids]
        asks = [[_plain(price), _plain(volume)] for price, volume in self.asks]
        reason = self.reason.value if self.reason is not None else None
        pre_settlement = _plain(self.pre_settlement)
        return {
            "symbol": self.symbol,
            "contract": self.contract,
            "environment": self.environment,
            "account_id": self.account_id,
            "source": self.source,
            "quality": self.quality.value,
            "available": self.available,
            "executable": self.executable,
            "live": self.quality
            in (
                QuoteQuality.EXECUTABLE,
                QuoteQuality.SIM_EXECUTABLE,
                QuoteQuality.DISPLAY_ONLY,
            ),
            "ts": self.ts.isoformat() if self.ts is not None else None,
            "last": _plain(self.last),
            "pre_settlement": pre_settlement,
            "pre_close": _plain(self.pre_close),
            "open": _plain(self.open_price),
            "high": _plain(self.high_price),
            "low": _plain(self.low_price),
            "avg": _plain(self.average_price),
            "volume": _plain(self.volume),
            "open_interest": _plain(self.open_interest),
            "turnover": _plain(self.turnover),
            "bid1": bids[0][0] if bids else None,
            "ask1": asks[0][0] if asks else None,
            "bids": bids,
            "asks": asks,
            "depth_levels": self.depth_levels,
            "capability": self.capability,
            "age_seconds": self.age_seconds,
            "quote_unavailable_reason": reason,
            "change_base_source": self.source if pre_settlement is not None else None,
            "change_unavailable_reason": (
                QuoteUnavailableReason.PRE_SETTLEMENT_MISSING.value
                if self.available and self.last is not None and pre_settlement is None
                else None
            ),
        }


@dataclass(frozen=True)
class _ParsedQuote:
    """候选解析结果（成功字段 + 失败原因；raw_payload 用于旧适配）。"""

    source: str
    payload: Mapping[str, Any] | None
    reason: QuoteUnavailableReason | None = None
    ts: datetime | None = None
    contract: str | None = None
    last: Decimal | None = None
    pre_settlement: Decimal | None = None
    pre_close: Decimal | None = None
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    average_price: Decimal | None = None
    volume: Decimal | None = None
    open_interest: Decimal | None = None
    turnover: Decimal | None = None
    bids: tuple[tuple[Decimal, Decimal], ...] = ()
    asks: tuple[tuple[Decimal, Decimal], ...] = ()
    depth_levels: int = 0

    @property
    def valid(self) -> bool:
        return self.reason is None


def _failure(
    source: str, reason: QuoteUnavailableReason, payload: Mapping[str, Any] | None
) -> _ParsedQuote:
    return _ParsedQuote(source=source, payload=payload, reason=reason)


def _parse_candidate(
    candidate: QuoteCandidate,
    *,
    requested_contract: str | None,
    account_id: int | None,
    now: datetime,
) -> _ParsedQuote:
    """校验单个候选：JSON 对象、来源、账号、时间、合约、最新价。"""
    source = candidate.source
    payload = candidate.payload
    if payload is None:
        return _failure(
            source, candidate.missing_reason or QuoteUnavailableReason.INVALID_PAYLOAD, None
        )
    if not isinstance(payload, Mapping):
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, None)
    seen_source = str(payload.get("source") or "")
    if seen_source != source:
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, None)
    if source == SOURCE_CTP:
        seen_account = payload.get("account_id")
        if (
            isinstance(seen_account, bool)
            or not isinstance(seen_account, int)
            or seen_account <= 0
            or account_id is None
            or seen_account != account_id
        ):
            # 账号不匹配的 CTP 快照绝不返回（INV-80-2），也不保留 raw payload。
            return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, None)

    # 到这里来源/账号已可信；后续即使时间/合约/价格非法，也保留 raw payload
    # 供 trade_gateway 的旧式校验（保护单需要区分合约不匹配与行情缺失）。
    raw: Mapping[str, Any] = payload
    ts = _parse_ts(payload.get("ts"))
    if ts is None:
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, raw)
    if (ts - now).total_seconds() > FUTURE_TOLERANCE_SECONDS:
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, raw)
    contract = normalize_contract(payload.get("contract"))
    if not contract:
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, raw)
    requested = normalize_contract(requested_contract)
    if requested and contract != requested:
        return _failure(source, QuoteUnavailableReason.CONTRACT_MISMATCH, raw)
    last = _positive_decimal(payload.get("last"))
    if last is None:
        return _failure(source, QuoteUnavailableReason.INVALID_PAYLOAD, raw)
    bids, asks, levels = _parse_depth(payload)
    return _ParsedQuote(
        source=source,
        payload=raw,
        ts=ts,
        contract=contract,
        last=last,
        pre_settlement=_positive_decimal(payload.get("pre_settlement")),
        pre_close=_positive_decimal(payload.get("pre_close")),
        open_price=_positive_decimal(payload.get("open")),
        high_price=_positive_decimal(payload.get("high")),
        low_price=_positive_decimal(payload.get("low")),
        average_price=_positive_decimal(payload.get("avg")),
        volume=_decimal(payload.get("volume")),
        open_interest=_decimal(payload.get("open_interest")),
        turnover=_decimal(payload.get("turnover")),
        bids=bids,
        asks=asks,
        depth_levels=levels,
    )


def _allowed_sources(
    *, environment: str, purpose: QuotePurpose, account_id: int | None
) -> tuple[str, ...]:
    """按环境/用途给出允许的候选源（顺序即失败原因优先级）。"""
    env = ENVIRONMENT_SIM if environment == ENVIRONMENT_SIM else ENVIRONMENT_LIVE
    if purpose is QuotePurpose.RESEARCH:
        return (SOURCE_TQ,)
    if env == ENVIRONMENT_SIM:
        return (SOURCE_TQ, SOURCE_CTP)
    if purpose is QuotePurpose.DISPLAY and account_id is None:
        return (SOURCE_TQ,)
    return (SOURCE_CTP,)


def _age_seconds(parsed: _ParsedQuote, now: datetime) -> float:
    assert parsed.ts is not None
    return (now - parsed.ts).total_seconds()


def _last_closed_segment(
    symbol: str, now: datetime
) -> tuple[datetime, datetime] | None:
    """返回 now 之前最近一个已结束的精确 session 段；盘中/未知品种返回 None。

    - ``now`` 落在任一段内 → 盘中，不能判 closed（盘中无新 tick 必须走 stale）；
    - 仅用静态 session 表，不判断节假日：节假日宽限期内没有新 tick 的快照
      仍按 age 判 stale，避免把盘中停更误判为收盘。
    """
    segments = trading_segments(
        symbol,
        now - timedelta(days=CLOSED_SESSION_LOOKBACK_DAYS),
        now + timedelta(days=1),
    )
    for start, end in segments:
        if start <= now < end:
            return None
    closed = [(start, end) for start, end in segments if end <= now]
    if not closed:
        return None
    return max(closed, key=lambda segment: segment[1])


def _in_closed_segment(
    parsed: _ParsedQuote, segment: tuple[datetime, datetime] | None
) -> bool:
    """快照时间是否属于最近一个已结束 session（含收尾秒）。"""
    if segment is None or parsed.ts is None:
        return False
    start, end = segment
    return start <= parsed.ts <= end


def _quality_for(
    *,
    environment: str,
    purpose: QuotePurpose,
    age: float,
    max_age_seconds: float | None,
    display_max_age_seconds: float,
    stale_max_age_seconds: float,
) -> QuoteQuality | None:
    """按用途/时效给质量；None 表示该候选超出用途允许时效。"""
    if purpose is QuotePurpose.RESEARCH:
        return QuoteQuality.RESEARCH_ONLY
    if purpose is QuotePurpose.DISPLAY:
        if age <= display_max_age_seconds:
            return QuoteQuality.DISPLAY_ONLY
        if age <= stale_max_age_seconds:
            return QuoteQuality.STALE
        return None
    limit = max_age_seconds if max_age_seconds is not None else DEFAULT_EXECUTION_MAX_AGE_SECONDS
    if age > limit:
        return None
    return (
        QuoteQuality.SIM_EXECUTABLE
        if environment == ENVIRONMENT_SIM
        else QuoteQuality.EXECUTABLE
    )


def _build_snapshot(
    parsed: _ParsedQuote,
    *,
    quality: QuoteQuality,
    environment: str,
    account_id: int | None,
    symbol: str,
    now: datetime,
    reason: QuoteUnavailableReason | None = None,
) -> QuoteSnapshot:
    age = _age_seconds(parsed, now) if parsed.ts is not None else None
    return QuoteSnapshot(
        account_id=account_id,
        environment=environment,
        symbol=symbol,
        contract=parsed.contract,
        ts=parsed.ts,
        last=parsed.last,
        pre_settlement=parsed.pre_settlement,
        pre_close=parsed.pre_close,
        open_price=parsed.open_price,
        high_price=parsed.high_price,
        low_price=parsed.low_price,
        average_price=parsed.average_price,
        volume=parsed.volume,
        open_interest=parsed.open_interest,
        turnover=parsed.turnover,
        bids=parsed.bids,
        asks=parsed.asks,
        depth_levels=parsed.depth_levels,
        source=parsed.source,
        quality=quality,
        reason=reason,
        age_seconds=round(age, 3) if age is not None else None,
        raw_payload=parsed.payload,
    )


def _unavailable(
    *,
    environment: str,
    account_id: int | None,
    symbol: str,
    contract: str | None,
    reason: QuoteUnavailableReason,
    source: str | None = None,
) -> QuoteSnapshot:
    return QuoteSnapshot(
        account_id=account_id,
        environment=environment,
        symbol=symbol,
        contract=normalize_contract(contract) or None,
        ts=None,
        last=None,
        source=source,
        quality=QuoteQuality.UNAVAILABLE,
        reason=reason,
    )


def select_quote(
    candidates: Sequence[QuoteCandidate],
    *,
    environment: str,
    purpose: QuotePurpose,
    symbol: str,
    requested_contract: str | None,
    account_id: int | None,
    now: datetime,
    max_age_seconds: float | None = None,
    display_max_age_seconds: float = DEFAULT_DISPLAY_MAX_AGE_SECONDS,
    stale_max_age_seconds: float = DEFAULT_STALE_MAX_AGE_SECONDS,
    lag_seconds: float = DEFAULT_SIM_SWITCH_LAG_SECONDS,
) -> QuoteSnapshot:
    """纯函数选源：只返回一份同源快照，不合并两源字段（INV-80-4）。"""
    env = ENVIRONMENT_SIM if environment == ENVIRONMENT_SIM else ENVIRONMENT_LIVE
    if purpose is QuotePurpose.EXECUTION and account_id is None:
        return _unavailable(
            environment=env,
            account_id=None,
            symbol=symbol,
            contract=requested_contract,
            reason=QuoteUnavailableReason.NO_ACTIVE_ACCOUNT,
        )

    allowed = _allowed_sources(
        environment=env, purpose=purpose, account_id=account_id
    )
    parsed: dict[str, _ParsedQuote] = {}
    for candidate in candidates:
        if candidate.source not in allowed or candidate.source in parsed:
            continue
        parsed[candidate.source] = _parse_candidate(
            candidate,
            requested_contract=requested_contract,
            account_id=account_id,
            now=now,
        )

    # 每个允许源都必须有候选；缺失时用该源的默认原因，避免静默返回其它源。
    for source in allowed:
        if source not in parsed:
            default_reason = (
                QuoteUnavailableReason.CTP_NO_TICK
                if source == SOURCE_CTP
                else QuoteUnavailableReason.TQ_NO_SNAPSHOT
            )
            parsed[source] = _failure(source, default_reason, None)

    # 收盘判定只在非研究用途生效：研究快照的语义始终是 research_only。
    closed_segment = (
        None if purpose is QuotePurpose.RESEARCH else _last_closed_segment(symbol, now)
    )
    usable: dict[str, tuple[_ParsedQuote, QuoteQuality]] = {}
    for source, item in parsed.items():
        if not item.valid:
            continue
        if _in_closed_segment(item, closed_segment):
            usable[source] = (item, QuoteQuality.CLOSED)
            continue
        age = _age_seconds(item, now)
        quality = _quality_for(
            environment=env,
            purpose=purpose,
            age=age,
            max_age_seconds=max_age_seconds,
            display_max_age_seconds=display_max_age_seconds,
            stale_max_age_seconds=stale_max_age_seconds,
        )
        if quality is not None:
            usable[source] = (item, quality)
        else:
            # 结构有效但超出执行时效：保留来源级 STALE 原因（设计 §7.4），
            # 避免把“过期”误报成 INVALID_PAYLOAD。
            parsed[source] = replace(
                item,
                reason=(
                    QuoteUnavailableReason.CTP_STALE
                    if source == SOURCE_CTP
                    else QuoteUnavailableReason.TQ_STALE
                ),
            )

    # 盘中/交易时效内的候选优先；只有全部来源都是收盘快照时才展示 closed。
    live: dict[str, tuple[_ParsedQuote, QuoteQuality]] = {
        source: value for source, value in usable.items() if value[1] is not QuoteQuality.CLOSED
    }
    closed: dict[str, tuple[_ParsedQuote, QuoteQuality]] = {
        source: value for source, value in usable.items() if value[1] is QuoteQuality.CLOSED
    }

    picked: tuple[_ParsedQuote, QuoteQuality] | None = None
    if live:
        if env == ENVIRONMENT_SIM and purpose in (
            QuotePurpose.EXECUTION,
            QuotePurpose.DISPLAY,
        ):
            tq = live.get(SOURCE_TQ)
            ctp = live.get(SOURCE_CTP)
            if tq is not None and (
                ctp is None or _age_seconds(tq[0], now) <= lag_seconds
            ):
                picked = tq
            elif ctp is not None:
                picked = ctp
            elif tq is not None:
                picked = tq
        elif env == ENVIRONMENT_LIVE and purpose is QuotePurpose.DISPLAY and account_id is None:
            picked = live.get(SOURCE_TQ)
        else:
            picked = live.get(allowed[0])
        if picked is None:
            # 允许源与候选失配时，退回最“新鲜”的有效候选，绝不返回不可用。
            picked = min(live.values(), key=lambda value: _age_seconds(value[0], now))
    elif closed:
        # 多个来源都只剩收盘快照：取时间最新的一份；同一时刻按允许源顺序
        # （SIM 为 TQ 优先）打破平局，避免旧 CTP 快照压过今日 TQ 收盘价。
        picked = max(
            closed.items(),
            key=lambda entry: (entry[1][0].ts or now, -allowed.index(entry[0])),
        )[1]

    if picked is None:
        # 无有效候选：优先暴露第一个允许源的失败原因（TQ 优先仅限 SIM/研究）。
        reason = QuoteUnavailableReason.INVALID_PAYLOAD
        for source in allowed:
            parsed_item = parsed.get(source)
            if parsed_item is not None and parsed_item.reason is not None:
                reason = parsed_item.reason
                break
        return _unavailable(
            environment=env,
            account_id=account_id,
            symbol=symbol,
            contract=requested_contract,
            reason=reason,
            source=allowed[0] if allowed else None,
        )

    item, quality = picked
    display_reason: QuoteUnavailableReason | None = None
    if (
        env == ENVIRONMENT_LIVE
        and purpose is QuotePurpose.DISPLAY
        and account_id is None
        and quality is not QuoteQuality.CLOSED
    ):
        # 无 active 账号的 TQ 只作研究参考，不能标记为实时展示源；
        # 收盘快照本身不可执行，保留 closed 以展示最后收盘价与涨跌幅。
        quality = QuoteQuality.RESEARCH_ONLY
        display_reason = QuoteUnavailableReason.NO_ACTIVE_ACCOUNT
    return _build_snapshot(
        item,
        quality=quality,
        environment=env,
        account_id=account_id,
        symbol=symbol,
        now=now,
        reason=display_reason,
    )


class QuoteSnapshotReader:
    """按环境/账号/用途读取单源行情快照（不负责订阅、不写 key）。

    - ``read_async`` 供 REST/API 等异步路径；可注入 ``bus`` 或 ``async_client``；
    - ``read_sync`` 供 trade_gateway 同步循环；可注入现成的 ``sync_client``，
      避免每个 tick 新建连接；未注入时按需创建并复用。
    """

    def __init__(
        self,
        *,
        bus: Any | None = None,
        async_client: Any | None = None,
        sync_client: Any | None = None,
        capability_client: Any | None = None,
        prefix: str | None = None,
    ) -> None:
        self._bus = bus
        self._async_client = async_client
        self._sync_client = sync_client
        # F80-C1：显式注入才读 capability 键（B 批既有读取 key 维度不变）。
        self._capability_client = capability_client
        self._prefix = prefix

    # ---- key 构造（INV-80-1/2/15）----

    @property
    def prefix(self) -> str:
        return self._prefix or settings.redis_key_prefix

    def tq_key(self, symbol: str) -> str:
        return f"{self.prefix}:md:last:{symbol}"

    def ctp_key(self, account_id: int, contract: str) -> str:
        return f"{self.prefix}:md:ctp:last:{int(account_id)}:{contract}"

    def capability_key(self, account_id: int, contract: str) -> str:
        return f"{self.prefix}:md:ctp:capability:{int(account_id)}:{contract}"

    def md_health_key(self, account_id: int) -> str:
        """CTP MD 账号级健康键（与 ``CtpBarPipeline.health_key`` 同源）。"""
        return f"{self.prefix}:md:ctp:health:{int(account_id)}"

    # ---- 原始读取 ----

    async def _get_async(
        self,
        *,
        source: str,
        symbol: str,
        account_id: int | None,
        contract: str | None,
    ) -> Any | None:
        """异步读原始快照：优先注入的 client，其次复用 MessageBus 的读取方法。"""
        if self._async_client is not None:
            key = (
                self.tq_key(symbol)
                if source == SOURCE_TQ
                else self.ctp_key(account_id or 0, contract or "")
            )
            return await self._async_client.get(key)
        if self._bus is None:
            from ..messaging.bus import MessageBus  # noqa: PLC0415 - 避免循环依赖

            self._bus = MessageBus()
        if source == SOURCE_CTP:
            getter = getattr(self._bus, "get_ctp_quote_snapshot", None)
            if callable(getter):
                if account_id is None or contract is None:
                    return None
                return await getter(account_id, contract)
        getter = getattr(self._bus, "get_quote_snapshot", None)
        if callable(getter):
            return await getter(symbol)
        key = (
            self.tq_key(symbol)
            if source == SOURCE_TQ
            else self.ctp_key(account_id or 0, contract or "")
        )
        return await self._bus.client.get(key)

    def _get_sync(self, key: str) -> str | None:
        if self._sync_client is None:
            import redis as redis_sync  # noqa: PLC0415 - 仅同步路径按需加载

            self._sync_client = redis_sync.Redis.from_url(
                settings.redis_url, decode_responses=True, socket_timeout=0.5
            )
        return cast("str | None", self._sync_client.get(key))

    # ---- F80-C1 capability（可选注入，不改变默认读取路径）----

    def _capability_document(self, raw: Any) -> tuple[str | None, str | None]:
        payload = self._load(raw)
        if payload is None:
            return None, None
        capability = str(payload.get("capability") or "").strip() or None
        state = str(payload.get("state") or "").strip() or None
        return capability, state

    def _read_capability_sync(
        self, account_id: int, contract: str
    ) -> tuple[str | None, str | None]:
        if self._capability_client is None:
            return None, None
        try:
            raw = self._capability_client.get(self.capability_key(account_id, contract))
        except Exception as exc:  # noqa: BLE001 - 能力探测是附加信息，失败不改变主快照
            logger.debug("读取 CTP capability 失败: %s", exc)
            return None, None
        return self._capability_document(raw)

    async def _read_capability_async(
        self, account_id: int, contract: str
    ) -> tuple[str | None, str | None]:
        if self._capability_client is None:
            return None, None
        try:
            raw = await self._capability_client.get(self.capability_key(account_id, contract))
        except Exception as exc:  # noqa: BLE001 - 同上
            logger.debug("读取 CTP capability 失败: %s", exc)
            return None, None
        return self._capability_document(raw)

    @staticmethod
    def _without_quote(
        snapshot: QuoteSnapshot,
        *,
        reason: QuoteUnavailableReason,
        capability: str | None,
    ) -> QuoteSnapshot:
        """把快照降级为不可用并清空同源价格/盘口（不得残留旧 tick 供执行）。"""
        return replace(
            snapshot,
            quality=QuoteQuality.UNAVAILABLE,
            reason=reason,
            capability=capability,
            ts=None,
            last=None,
            pre_settlement=None,
            pre_close=None,
            open_price=None,
            high_price=None,
            low_price=None,
            average_price=None,
            volume=None,
            open_interest=None,
            turnover=None,
            bids=(),
            asks=(),
            depth_levels=0,
            age_seconds=None,
            raw_payload=None,
        )

    @staticmethod
    def _apply_capability(
        snapshot: QuoteSnapshot,
        capability: str | None,
        state: str | None,
    ) -> QuoteSnapshot:
        """用 capability 细化不可用原因；不改同源价格/盘口（INV-80-4）。

        F80-C1 硬约束：
        - ``session_down`` 优先于快照新鲜度——断线后 TTL 内仍可能读到最后一笔
          快照，但执行链不得把它当成可执行行情（inventory §8.8）；
        - 只有 ``capability=verified``（收到合约匹配的首 tick）才能 available；
          重连后 ``pending/unknown`` 期间旧快照即使未过期也降级为
          ``CTP_SESSION_NOT_READY``，防止恢复窗口内用上一会话价格报单；
        - 没有 capability 记录时保持 F80-B 既有行为（不把未接入 C1 的路径打死）。
        """
        if not capability:
            return snapshot
        if snapshot.quality is QuoteQuality.CLOSED:
            # 收盘快照不是执行快照：session_down/market_closed 等会话能力状态
            # 不影响展示最后收盘价，只附加 capability 便于观测。
            return replace(snapshot, capability=capability)
        if capability == "session_down":
            return QuoteSnapshotReader._without_quote(
                snapshot,
                reason=QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE,
                capability=capability,
            )
        # F80 交叉校验：只有 verified + subscribed 才是可执行会话状态。
        # 仅凭 capability=verified 不够——退订后/重置期间 subs 可能已不是
        # subscribed，旧 capability 键不能单独放行。
        ready = capability == "verified" and state == "subscribed"
        if snapshot.available and not ready:
            if state == "unsubscribed":
                reason = QuoteUnavailableReason.CTP_NOT_SUBSCRIBED
            elif capability in ("unknown", "pending") or capability == "verified":
                reason = QuoteUnavailableReason.CTP_SESSION_NOT_READY
            else:
                reason = _CAPABILITY_REASONS.get(
                    capability, QuoteUnavailableReason.CTP_SESSION_NOT_READY
                )
            return QuoteSnapshotReader._without_quote(
                snapshot, reason=reason, capability=capability
            )
        if snapshot.available:
            return replace(snapshot, capability=capability)
        snapshot_reason: QuoteUnavailableReason | None = snapshot.reason
        if snapshot_reason in (
            None,
            QuoteUnavailableReason.CTP_NO_TICK,
            QuoteUnavailableReason.CTP_NOT_SUBSCRIBED,
        ):
            if capability == "unknown" and state == "unsubscribed":
                snapshot_reason = QuoteUnavailableReason.CTP_NOT_SUBSCRIBED
            elif capability == "unknown":
                snapshot_reason = QuoteUnavailableReason.CTP_NO_TICK
            elif snapshot_reason is None:
                snapshot_reason = _CAPABILITY_REASONS.get(capability)
            else:
                snapshot_reason = _CAPABILITY_REASONS.get(capability, snapshot_reason)
        return replace(snapshot, capability=capability, reason=snapshot_reason)

    @staticmethod
    def _load(raw: Any) -> Mapping[str, Any] | None:
        if raw is None or raw == "":
            return None
        if isinstance(raw, Mapping):
            return raw
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                return None
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _valid_account(account_id: int | None) -> bool:
        return (
            isinstance(account_id, int)
            and not isinstance(account_id, bool)
            and account_id > 0
        )

    def _plan(
        self,
        *,
        environment: str,
        purpose: QuotePurpose,
        account_id: int | None,
        contract: str | None,
    ) -> tuple[str, tuple[str, ...], str | None, bool]:
        env = ENVIRONMENT_SIM if environment == ENVIRONMENT_SIM else ENVIRONMENT_LIVE
        sources = _allowed_sources(
            environment=env, purpose=purpose, account_id=account_id
        )
        resolved = normalize_contract(contract) or None
        return env, sources, resolved, self._valid_account(account_id)

    def _finalize(
        self,
        candidates: list[QuoteCandidate],
        *,
        environment: str,
        purpose: QuotePurpose,
        symbol: str,
        contract: str | None,
        account_id: int | None,
        now: datetime,
        max_age_seconds: float | None,
        redis_failed: bool,
    ) -> QuoteSnapshot:
        snapshot = select_quote(
            candidates,
            environment=environment,
            purpose=purpose,
            symbol=symbol,
            requested_contract=contract,
            account_id=account_id,
            now=now,
            max_age_seconds=max_age_seconds,
        )
        if (
            not snapshot.available
            and redis_failed
            and snapshot.reason
            in (
                QuoteUnavailableReason.TQ_NO_SNAPSHOT,
                QuoteUnavailableReason.CTP_NO_TICK,
            )
        ):
            snapshot = replace(
                snapshot,
                reason=QuoteUnavailableReason.REDIS_UNAVAILABLE,
                source=snapshot.source or SOURCE_CTP,
            )
        return snapshot

    # ---- 对外 API ----

    def read_tq_contract_sync(self, symbol: str) -> str | None:
        """只读 TQ 快照内的合约代码（供主力合约解析，不做时效/价格校验）。

        为什么要单独出口而不是复用 ``read_sync``：主力合约不因快照过期而改变，
        收盘后（尤其无夜盘品种 15:00 后）仍需把 ``CZCE.CF701`` 解析成 ``CF701``；
        ``read_sync`` 会按用途给 stale/closed 且不再保证保留 contract。这里只取
        结构可信的 TQ 快照合约（source=tq、contract/underlying_symbol 可解析），
        绝不读取 CTP 账号级 key，也不返回价格/盘口。

        Redis/连接异常向上抛，由调用方决定冷却与回退（把“行情服务挂了”与
        “该品种没有快照”区分开，避免误把主力合约降级成占位 9999）。
        """
        raw = self._get_sync(self.tq_key(symbol))
        payload = self._load(raw)
        if payload is None:
            return None
        if str(payload.get("source") or "") != SOURCE_TQ:
            return None
        return (
            normalize_contract(payload.get("contract") or payload.get("underlying_symbol"))
            or None
        )

    def read_md_health_sync(self, account_id: int) -> Mapping[str, Any] | None:
        """读取 CTP MD 账号级健康键（CTP-D 保护单状态机）。

        key 缺失/Redis 异常/JSON 损坏一律返回 None，由调用方 fail-closed
        判为 MD 不健康（保护单不得凭猜测使用 CTP 行情）。
        """
        if not self._valid_account(account_id):
            return None
        key = self.md_health_key(account_id)
        try:
            raw = self._get_sync(key)
        except Exception as exc:  # noqa: BLE001 - 健康读取失败按不可用
            logger.warning("读取 CTP MD 健康快照失败 key=%s: %s", key, exc)
            return None
        return self._load(raw)

    def read_ctp_sync(
        self,
        *,
        account_id: int,
        symbol: str,
        contract: str | None,
        now: datetime | None = None,
        max_age_seconds: float | None = None,
    ) -> QuoteSnapshot:
        """只读本账号 CTP 快照（保护单 MD 健康判定，绝不回退 TQ/其它源）。

        与 ``read_sync`` 的区别：不按环境/用途选源，LIVE 保护单需要独立判断
        「CTP 这一路是否健康」，SIM 的 TQ 回退走 ``read_tq_fallback_sync``。
        capability ``session_down`` 仍优先把快照降级为不可用。
        """
        current = now or datetime.now()
        resolved = normalize_contract(contract) or None
        if not self._valid_account(account_id):
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=account_id,
                symbol=symbol,
                contract=resolved,
                reason=QuoteUnavailableReason.NO_ACTIVE_ACCOUNT,
                source=SOURCE_CTP,
            )
        if not resolved:
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=account_id,
                symbol=symbol,
                contract=None,
                reason=QuoteUnavailableReason.CONTRACT_MISMATCH,
                source=SOURCE_CTP,
            )
        key = self.ctp_key(account_id, resolved)
        redis_failed = False
        try:
            raw = self._get_sync(key)
        except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
            logger.warning("读取 CTP 行情快照失败 key=%s: %s", key, exc)
            redis_failed = True
            raw = None
        snapshot = self._finalize(
            [
                QuoteCandidate(
                    SOURCE_CTP, self._load(raw), QuoteUnavailableReason.CTP_NO_TICK
                )
            ],
            environment=ENVIRONMENT_LIVE,
            purpose=QuotePurpose.EXECUTION,
            symbol=symbol,
            contract=resolved,
            account_id=account_id,
            now=current,
            max_age_seconds=(
                max_age_seconds
                if max_age_seconds is not None
                else DEFAULT_EXECUTION_MAX_AGE_SECONDS
            ),
            redis_failed=redis_failed,
        )
        capability, state = self._read_capability_sync(account_id, resolved)
        return self._apply_capability(snapshot, capability, state)

    def read_tq_fallback_sync(
        self,
        *,
        symbol: str,
        contract: str | None,
        max_age_seconds: float,
        now: datetime | None = None,
    ) -> QuoteSnapshot:
        """只读 TQ 快照并做保护单回退校验（CTP-D，仅 reduce-only 使用）。

        与 ``read_sync`` 的区别：不走环境选源，也不把收盘快照当可用；只有
        「新鲜（≤max_age）+ 同合约 + last>0 + 非 closed」才返回可用的
        ``display_only`` 快照（**绝不 executable**）；payload 若显式
        ``available=false``/``quality=closed`` 亦直接拒绝（不能只看 ts）；
        过期/收盘/缺失分别给出 ``TQ_STALE``/``MARKET_CLOSED``/``TQ_NO_SNAPSHOT``，
        调用方据此分流 P1/P0。
        """
        current = now or datetime.now()
        resolved = normalize_contract(contract) or None
        if not resolved:
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=None,
                symbol=symbol,
                contract=None,
                reason=QuoteUnavailableReason.CONTRACT_MISMATCH,
                source=SOURCE_TQ,
            )
        key = self.tq_key(symbol)
        redis_failed = False
        try:
            raw = self._get_sync(key)
        except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
            logger.warning("读取 TQ 回退行情失败 key=%s: %s", key, exc)
            redis_failed = True
            raw = None
        payload = self._load(raw)
        if isinstance(payload, Mapping):
            # P1：不能只靠 ts 判可用——payload 若显式 available=false 或
            # quality=closed，即使时间戳在 5s 内也不得作为当前触发价。
            quality = str(payload.get("quality") or "").strip().lower()
            available = payload.get("available")
            if quality == QuoteQuality.CLOSED.value:
                return _unavailable(
                    environment=ENVIRONMENT_LIVE,
                    account_id=None,
                    symbol=symbol,
                    contract=resolved,
                    reason=QuoteUnavailableReason.MARKET_CLOSED,
                    source=SOURCE_TQ,
                )
            if available is False or quality == QuoteQuality.UNAVAILABLE.value:
                return _unavailable(
                    environment=ENVIRONMENT_LIVE,
                    account_id=None,
                    symbol=symbol,
                    contract=resolved,
                    reason=QuoteUnavailableReason.INVALID_PAYLOAD,
                    source=SOURCE_TQ,
                )
        parsed = _parse_candidate(
            QuoteCandidate(SOURCE_TQ, payload, QuoteUnavailableReason.TQ_NO_SNAPSHOT),
            requested_contract=resolved,
            account_id=None,
            now=current,
        )
        if not parsed.valid:
            reason = (
                QuoteUnavailableReason.REDIS_UNAVAILABLE
                if redis_failed and parsed.reason is QuoteUnavailableReason.TQ_NO_SNAPSHOT
                else parsed.reason or QuoteUnavailableReason.INVALID_PAYLOAD
            )
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=None,
                symbol=symbol,
                contract=resolved,
                reason=reason,
                source=SOURCE_TQ,
            )
        if _in_closed_segment(parsed, _last_closed_segment(symbol, current)):
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=None,
                symbol=symbol,
                contract=resolved,
                reason=QuoteUnavailableReason.MARKET_CLOSED,
                source=SOURCE_TQ,
            )
        if _age_seconds(parsed, current) > max_age_seconds:
            return _unavailable(
                environment=ENVIRONMENT_LIVE,
                account_id=None,
                symbol=symbol,
                contract=resolved,
                reason=QuoteUnavailableReason.TQ_STALE,
                source=SOURCE_TQ,
            )
        return _build_snapshot(
            parsed,
            quality=QuoteQuality.DISPLAY_ONLY,
            environment=ENVIRONMENT_LIVE,
            account_id=None,
            symbol=symbol,
            now=current,
        )

    def read_sync(
        self,
        *,
        environment: str,
        account_id: int | None,
        symbol: str,
        contract: str | None,
        purpose: QuotePurpose = QuotePurpose.EXECUTION,
        now: datetime | None = None,
        max_age_seconds: float | None = None,
    ) -> QuoteSnapshot:
        """同步读取（trade_gateway 保护单/R-10/执行定价）。"""
        env, sources, resolved, valid_account = self._plan(
            environment=environment,
            purpose=purpose,
            account_id=account_id,
            contract=contract,
        )
        current = now or datetime.now()
        candidates: list[QuoteCandidate] = []
        redis_failed = False
        for source in sources:
            if source == SOURCE_TQ:
                key = self.tq_key(symbol)
                try:
                    raw = self._get_sync(key)
                except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
                    logger.warning("读取 TQ 行情快照失败 key=%s: %s", key, exc)
                    redis_failed = True
                    raw = None
                candidates.append(
                    QuoteCandidate(
                        SOURCE_TQ,
                        self._load(raw),
                        QuoteUnavailableReason.TQ_NO_SNAPSHOT,
                    )
                )
                continue
            if not valid_account or not resolved or account_id is None:
                candidates.append(
                    QuoteCandidate(
                        SOURCE_CTP,
                        None,
                        QuoteUnavailableReason.NO_ACTIVE_ACCOUNT
                        if not valid_account
                        else QuoteUnavailableReason.CONTRACT_MISMATCH,
                    )
                )
                continue
            key = self.ctp_key(account_id, resolved)
            try:
                raw = self._get_sync(key)
            except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
                logger.warning("读取 CTP 行情快照失败 key=%s: %s", key, exc)
                redis_failed = True
                raw = None
            candidates.append(
                QuoteCandidate(
                    SOURCE_CTP, self._load(raw), QuoteUnavailableReason.CTP_NO_TICK
                )
            )
        snapshot = self._finalize(
            candidates,
            environment=env,
            purpose=purpose,
            symbol=symbol,
            contract=resolved,
            account_id=account_id,
            now=current,
            max_age_seconds=max_age_seconds,
            redis_failed=redis_failed,
        )
        if snapshot.source == SOURCE_CTP and valid_account and resolved and isinstance(account_id, int):
            capability, state = self._read_capability_sync(account_id, resolved)
            snapshot = self._apply_capability(snapshot, capability, state)
        return snapshot

    async def read_async(
        self,
        *,
        environment: str,
        account_id: int | None,
        symbol: str,
        contract: str | None,
        purpose: QuotePurpose = QuotePurpose.DISPLAY,
        now: datetime | None = None,
        max_age_seconds: float | None = None,
    ) -> QuoteSnapshot:
        """异步读取（REST/API）。"""
        env, sources, resolved, valid_account = self._plan(
            environment=environment,
            purpose=purpose,
            account_id=account_id,
            contract=contract,
        )
        current = now or datetime.now()
        candidates: list[QuoteCandidate] = []
        redis_failed = False
        for source in sources:
            if source == SOURCE_TQ:
                key = self.tq_key(symbol)
                try:
                    raw = await self._get_async(
                        source=SOURCE_TQ,
                        symbol=symbol,
                        account_id=account_id,
                        contract=resolved,
                    )
                except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
                    logger.warning("读取 TQ 行情快照失败 key=%s: %s", key, exc)
                    redis_failed = True
                    raw = None
                candidates.append(
                    QuoteCandidate(
                        SOURCE_TQ,
                        self._load(raw),
                        QuoteUnavailableReason.TQ_NO_SNAPSHOT,
                    )
                )
                continue
            if not valid_account or not resolved or account_id is None:
                candidates.append(
                    QuoteCandidate(
                        SOURCE_CTP,
                        None,
                        QuoteUnavailableReason.NO_ACTIVE_ACCOUNT
                        if not valid_account
                        else QuoteUnavailableReason.CONTRACT_MISMATCH,
                    )
                )
                continue
            key = self.ctp_key(account_id, resolved)
            try:
                raw = await self._get_async(
                    source=SOURCE_CTP,
                    symbol=symbol,
                    account_id=account_id,
                    contract=resolved,
                )
            except Exception as exc:  # noqa: BLE001 - Redis 失败转显式不可用
                logger.warning("读取 CTP 行情快照失败 key=%s: %s", key, exc)
                redis_failed = True
                raw = None
            candidates.append(
                QuoteCandidate(
                    SOURCE_CTP, self._load(raw), QuoteUnavailableReason.CTP_NO_TICK
                )
            )
        snapshot = self._finalize(
            candidates,
            environment=env,
            purpose=purpose,
            symbol=symbol,
            contract=resolved,
            account_id=account_id,
            now=current,
            max_age_seconds=max_age_seconds,
            redis_failed=redis_failed,
        )
        if snapshot.source == SOURCE_CTP and valid_account and resolved and isinstance(account_id, int):
            capability, state = await self._read_capability_async(account_id, resolved)
            snapshot = self._apply_capability(snapshot, capability, state)
        return snapshot
