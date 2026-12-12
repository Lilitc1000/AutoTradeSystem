"""主力合约解析服务：品种 → 当前主力合约代码。

背景：交易/信号/行情链路以品种（symbol）为粒度，但下单与行情确认必须落到
具体合约（contract）。此前 Instrument.contract 是 rb9999 静态占位，且本地
配置只维护少数品种，导致 CF/CJ/AP/jd/lh 等品种兜底 9999 后与 TQ 快照
（CZCE.CF701 等）比对失败（quote_reader CONTRACT_MISMATCH，2026-11-16 夜盘
验收 FAIL）。

解析优先级（覆盖全部 86 个注册品种）：
1. TQ 快照：Redis ``md:last:{symbol}`` 的 ``contract`` / ``underlying_symbol``
   —— 真实主力（tq_stream 订阅 KQ.m@ 后由 TQ 返回 underlying_symbol），
   30s TTL 缓存，Redis 故障时 60s 冷却后重试；
2. 本地配置（data/main_contracts.json）——由 refresh() 用日线持仓量定期更新；
3. 交易所主力月份规则——无 TQ 快照且无配置时的**合法合约**兜底（只保证代码
   合法，不代表按持仓量判定；真正的盘中主力判定由 TQ 完成）；
4. ``{symbol}9999`` 占位（保持与 Instrument 的契约一致）。

为什么不再用 akshare 实时接口刷新：futures_zh_spot 在当前版本存在 Length
mismatch bug，且 TQ 快照已携带真实主力合约（以持仓量为准），本地无需重复
拉日线。``refresh()`` 仅保留为无 TQ 环境/人工校准的离线兜底。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

from futures_trading.common.instrument import Exchange

from ....common.contract_codes import active_contract_codes
from ....common.instrument_registry import get_instrument, known_symbols

if TYPE_CHECKING:
    from ...infrastructure.market_data.quote_reader import QuoteSnapshotReader

logger = logging.getLogger(__name__)

# 配置文件位置：repo/backend/data/main_contracts.json
CONFIG_PATH = Path(__file__).resolve().parents[5] / "data" / "main_contracts.json"

# TQ 快照主力合约缓存：tq_stream 无论是否有 tick 每 30s 兜底刷新快照键，
# 主力换月以天计——30s 足以跟随换月，又避免列表页每 5s 轮询 × 百品种直读 Redis。
_LIVE_CACHE_TTL_SECONDS = 30.0
# Redis 不可用时冷却 60s：行情服务故障期间不得让每个 REST 请求都阻塞等超时。
_LIVE_ERROR_COOLDOWN_SECONDS = 60.0

_ALL_MONTHS = tuple(range(1, 13))

# 主力活跃交割月（交易所规则兜底，最低优先级；TQ 快照/本地配置优先）。
# 依据：各品种流动性集中于这些交割月；逐月品种（有色/原油等）每月都有合约。
# 仅用于无行情源时给出**合法**合约代码，不参与持仓量判定。
_MAIN_MONTH_OVERRIDES: dict[str, tuple[int, ...]] = {
    # 上期所：螺纹/热卷/线材主力 1/5/10；贵金属 6/12；有色/合金逐月
    "rb": (1, 5, 10),
    "hc": (1, 5, 10),
    "wr": (1, 5, 10),
    "au": (6, 12),
    "ag": (6, 12),
    "cu": _ALL_MONTHS,
    "al": _ALL_MONTHS,
    "zn": _ALL_MONTHS,
    "pb": _ALL_MONTHS,
    "ni": _ALL_MONTHS,
    "sn": _ALL_MONTHS,
    "ss": _ALL_MONTHS,
    "ad": _ALL_MONTHS,
    # 上期能源：原油逐月；集运指数按月挂牌（近月为主力）
    "sc": _ALL_MONTHS,
    "ec": _ALL_MONTHS,
    # 中金所股指：当月/下月/季月连续挂牌（取最近月，与实际主力最接近）
    "IF": _ALL_MONTHS,
    "IH": _ALL_MONTHS,
    "IC": _ALL_MONTHS,
    "IM": _ALL_MONTHS,
}
# 交易所默认活跃月份（未在 overrides 的品种）：商品 1/5/9、国债季月。
_DEFAULT_MAIN_MONTHS: dict[Exchange, tuple[int, ...]] = {
    Exchange.SHFE: (1, 5, 9),
    Exchange.DCE: (1, 5, 9),
    Exchange.CZCE: (1, 5, 9),
    Exchange.GFEX: (1, 5, 9),
    Exchange.INE: (1, 5, 9),
    Exchange.CFFEX: (3, 6, 9, 12),
}

_lock = threading.Lock()
_cache: dict[str, str] = {}
_loaded = False
# 动态解析缓存：{symbol: (monotonic 时间, 合约或空串)}
_live_cache: dict[str, tuple[float, str]] = {}
_live_error_until = 0.0
_live_reader: QuoteSnapshotReader | None = None


def _load() -> None:
    global _loaded
    if _loaded:
        return
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            contracts = data.get("contracts", data)
            if isinstance(contracts, dict):
                _cache.update({str(k): str(v) for k, v in contracts.items()})
        except (json.JSONDecodeError, OSError):
            pass  # 配置损坏时静默回退占位
    _loaded = True


def _save() -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps({"updated": str(date.today()), "contracts": _cache}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _normalize_contract(value: object) -> str:
    """合约归一化：去掉交易所前缀（``CZCE.CF701`` → ``CF701``）。"""
    text = str(value or "").strip()
    return text.split(".")[-1] if "." in text else text


def _belongs_to(symbol: str, contract: str) -> bool:
    """合约代码是否属于该品种且月份合法（防快照/配置污染的 fail-closed 校验）。"""
    code = _normalize_contract(contract)
    if not code or not code.upper().startswith(symbol.upper()):
        return False
    digits = code[len(symbol) :]
    # 郑商所 3 位（CF701）、其余交易所 4 位（rb2701）；月份必须 01–12
    if not digits.isdigit() or len(digits) not in (3, 4):
        return False
    return 1 <= int(digits[-2:]) <= 12


def _snapshot_contract(symbol: str) -> str | None:
    """读取 TQ 快照内主力合约（带 TTL 缓存与 Redis 故障冷却）。

    只做“合约代码”读取：收盘后快照仍可解析主力，不受行情时效影响；
    没有快照时负缓存 30s，避免未订阅品种每次都打 Redis。
    """
    global _live_error_until, _live_reader
    now = time.monotonic()
    cached = _live_cache.get(symbol)
    if cached is not None and now - cached[0] < _LIVE_CACHE_TTL_SECONDS:
        return cached[1] or None
    if now < _live_error_until:
        return None
    if _live_reader is None:
        # 延迟导入：QuoteSnapshotReader 依赖 Redis/总线适配层；本模块也可能在
        # 仅需静态映射的进程里被加载，不应常驻更多依赖。
        from ...infrastructure.market_data.quote_reader import QuoteSnapshotReader  # noqa: PLC0415 - 延迟导入 QuoteSnapshotReader，避免静态映射场景加载 Redis 适配层

        _live_reader = QuoteSnapshotReader()
    try:
        contract = _normalize_contract(_live_reader.read_tq_contract_sync(symbol)) or None
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时回退配置/规则，不能拖垮行情 API
        logger.warning("读取 TQ 快照主力合约失败 symbol=%s: %s", symbol, exc)
        _live_error_until = now + _LIVE_ERROR_COOLDOWN_SECONDS
        return None
    if contract is not None and not _belongs_to(symbol, contract):
        logger.warning("TQ 快照合约与品种不匹配，已忽略 symbol=%s contract=%s", symbol, contract)
        contract = None
    _live_cache[symbol] = (now, contract or "")
    return contract


def rule_contract(symbol: str) -> str:
    """按交易所主力月份规则推导候选合约（无快照/无配置时的合法合约兜底）。

    取「当前月起最近的活跃交割月」：郑商所合约月份为 3 位（CF701），
    其余交易所 4 位（rb2701）。未知品种返回空串（调用方回退占位）。
    """
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return ""
    months = _MAIN_MONTH_OVERRIDES.get(symbol) or _DEFAULT_MAIN_MONTHS.get(instrument.exchange)
    if not months:
        return ""
    active = set(months)
    year, month = datetime.now().year, datetime.now().month
    for _ in range(24):
        if month in active:
            if instrument.exchange is Exchange.CZCE:
                return f"{symbol}{year % 10}{month:02d}"
            return f"{symbol}{year % 100:02d}{month:02d}"
        month += 1
        if month == 13:
            month = 1
            year += 1
    return ""


def resolve(symbol: str) -> str:
    """品种 → 当前主力合约代码（TQ 快照 → 配置 → 交易所规则 → 9999 占位）。"""
    live = _snapshot_contract(symbol)
    if live:
        return live
    with _lock:
        _load()
        configured = _cache.get(symbol)
    if configured:
        contract = _normalize_contract(configured)
        if _belongs_to(symbol, contract):
            return contract
    rule = rule_contract(symbol)
    if rule:
        return rule
    return f"{symbol}9999"


def snapshot() -> dict[str, str]:
    """全部已解析的主力映射（供 API/前端展示）。"""
    with _lock:
        _load()
        return dict(_cache)


def update(symbol: str, contract: str) -> None:
    """手动/自动更新单个品种的主力合约（调用方负责持久化）。

    注意：运行期 ``resolve()`` 优先使用 TQ 快照（真实主力），本函数写入的配置
    仅在无 TQ 快照时生效；换月后由 TQ 快照自动覆盖，无需人工同步。
    """
    if not contract.startswith(symbol):
        raise ValueError(f"contract({contract}) 必须以 symbol({symbol}) 开头")
    with _lock:
        _load()
        _cache[symbol] = contract
        _save()


def refresh(symbols: list[str] | None = None, *, months: int = 18) -> dict[str, str]:
    """用日线持仓量刷新主力映射（期货行业标准：持仓量最大的近月合约）。

    每个 symbol 拉取候选合约日线（_contract_codes 生成近 months 个月的
    交割月代码），取最近一个有持仓量数据且持仓最大的合约。
    仅在无 TQ 快照/离线校准时需要；运行期 ``resolve()`` 以 TQ 快照优先。
    """
    import akshare as ak

    targets = symbols or known_symbols()
    changed: dict[str, str] = {}
    for symbol in targets:
        # 两阶段：① 先取该品种所有候选合约日线，找出"数据源最新日期"；
        # ② 只比较该日期仍在更新（未交割）的合约持仓量——避免已停牌合约
        # 的残留持仓量误判为主力（实测 rb 曾误选已交割的 rb2607/rb2610）。
        series: dict[str, Any] = {}
        max_date = None
        for code in active_contract_codes(symbol, future=months, past=2):
            try:
                df = ak.futures_zh_daily_sina(symbol=code)
            except Exception:  # noqa: BLE001 - 新浪单合约无数据/已下市，跳过继续下一合约
                continue
            if df is None or df.empty or "hold" not in df.columns:
                continue
            df = df.sort_values("date")
            last_day = pd.Timestamp(df.iloc[-1]["date"])
            series[code] = (df, last_day)
            if max_date is None or last_day > max_date:
                max_date = last_day

        best_contract, best_oi = None, -1.0
        for code, (df, last_day) in series.items():
            if max_date is None or last_day < max_date:
                continue  # 该合约已停牌/交割（数据不再更新）
            try:
                oi = float(df.iloc[-1]["hold"])
            except (TypeError, ValueError):
                continue
            if oi > best_oi:
                best_contract, best_oi = code, oi

        if best_contract:
            with _lock:
                _load()
                if _cache.get(symbol) != best_contract:
                    _cache[symbol] = best_contract
                    changed[symbol] = best_contract
    with _lock:
        _save()
    return changed


def main_contract_rows() -> list[dict[str, Any]]:
    """给 API 用的列表（symbol + contract）。"""
    with _lock:
        _load()
        return [{"symbol": s, "contract": c} for s, c in sorted(_cache.items())]
