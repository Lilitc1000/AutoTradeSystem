"""主力合约解析服务：品种 → 当前主力合约代码。

背景：交易/信号链路以品种（symbol）为粒度，但下单必须落到具体合约
（contract）。此前 Instrument.contract 是 rb9999 静态占位，无法真实下单。

策略（免费数据源约束下的多级方案）：
1. 本地配置（data/main_contracts.json）——由 refresh() 用日线持仓量定期更新
   （单合约日线有全历史+持仓量，akshare 新浪源免费可得）；
2. 兜底：{symbol}9999 占位（保持与 Instrument 的契约兼容）。
3. （可选增强）实盘/SimNow 环境下可由 CTP 实时持仓量覆盖配置。

为什么不用实时行情接口：akshare futures_zh_spot 在当前版本存在
Length mismatch bug，且盘中判定主力应以持仓量为准（期货行业标准），
日线持仓量每日更新足够（主力切换以日计）。
"""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd  # noqa: TCH002 用于日期差计算

from ...common.contract_codes import active_contract_codes
from ...common.instrument_registry import known_symbols

# 配置文件位置：repo/backend/data/main_contracts.json
CONFIG_PATH = Path(__file__).resolve().parents[4] / "data" / "main_contracts.json"

_lock = threading.Lock()
_cache: dict[str, str] = {}
_loaded = False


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


def resolve(symbol: str) -> str:
    """品种 → 当前主力合约代码（配置优先，兜底 {symbol}9999 占位）。"""
    with _lock:
        _load()
        return _cache.get(symbol) or f"{symbol}9999"


def snapshot() -> dict[str, str]:
    """全部已解析的主力映射（供 API/前端展示）。"""
    with _lock:
        _load()
        return dict(_cache)


def update(symbol: str, contract: str) -> None:
    """手动/自动更新单个品种的主力合约（调用方负责持久化）。"""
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
            except Exception:  # noqa: BLE001 合约无数据/已下市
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
