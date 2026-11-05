#!/usr/bin/env python3
"""生成品种目录（全市场品种 + 合约元数据）→ instrument_catalog.json

用法（容器内）：
    python scripts/data/fetch_instruments.py

数据来源：
- 品种清单（代码/名称/交易所）：新浪主力连续列表（akshare futures_display_main_sina）
- 合约乘数 / 最小变动价位 / 保证金率：内置元数据表（交易所公开规则，手工维护）
  ——akshare 无免费的乘数/保证金接口，故以内置表为准；缺失项给保守默认值
    并标 estimated=true（前端/风控可据此提示"元数据待校准"）。

产出：src/futures_trading/common/instrument_catalog.json（registry 加载，见 instrument_registry）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# 品种代码 → (中文名, 交易所, 合约乘数, 最小变动价位, 保证金率)
# 交易所代码：SHFE 上期所 / DCE 大商所 / CZCE 郑商所 / CFFEX 中金所 / GFEX 广期所
# 保证金率为交易所常见基准（会随行情调整），仅用于估算——真实值以柜台查询为准。
_META: dict[str, tuple[str, str, str, str, str]] = {
    # ---- 上期所 ----
    "rb": ("螺纹钢", "SHFE", "10", "1", "0.13"),
    "hc": ("热卷", "SHFE", "10", "1", "0.13"),
    "cu": ("铜", "SHFE", "5", "10", "0.12"),
    "al": ("铝", "SHFE", "5", "5", "0.12"),
    "zn": ("锌", "SHFE", "5", "5", "0.13"),
    "pb": ("铅", "SHFE", "5", "5", "0.13"),
    "ni": ("镍", "SHFE", "1", "10", "0.15"),
    "sn": ("锡", "SHFE", "1", "10", "0.15"),
    "au": ("黄金", "SHFE", "1000", "0.02", "0.12"),
    "ag": ("白银", "SHFE", "15", "1", "0.14"),
    "ru": ("天然橡胶", "SHFE", "10", "5", "0.15"),
    "bu": ("沥青", "SHFE", "10", "1", "0.15"),
    "fu": ("燃油", "SHFE", "10", "1", "0.15"),
    "sp": ("纸浆", "SHFE", "10", "2", "0.13"),
    "sc": ("原油", "INE", "1000", "0.1", "0.15"),
    "lu": ("低硫燃油", "INE", "10", "1", "0.15"),
    "ss": ("不锈钢", "SHFE", "5", "5", "0.14"),
    "ao": ("氧化铝", "SHFE", "20", "1", "0.14"),
    "br": ("丁二烯橡胶", "SHFE", "5", "5", "0.15"),
    "wr": ("线材", "SHFE", "10", "1", "0.15"),
    "nr": ("20号胶", "INE", "10", "5", "0.15"),
    # ---- 大商所 ----
    "i": ("铁矿石", "DCE", "100", "0.5", "0.16"),
    "j": ("焦炭", "DCE", "100", "0.5", "0.20"),
    "jm": ("焦煤", "DCE", "60", "0.5", "0.20"),
    "m": ("豆粕", "DCE", "10", "1", "0.11"),
    "y": ("豆油", "DCE", "10", "2", "0.12"),
    "a": ("豆一", "DCE", "10", "1", "0.13"),
    "b": ("豆二", "DCE", "10", "1", "0.13"),
    "p": ("棕榈油", "DCE", "10", "2", "0.13"),
    "c": ("玉米", "DCE", "10", "1", "0.11"),
    "cs": ("玉米淀粉", "DCE", "10", "1", "0.10"),
    "jd": ("鸡蛋", "DCE", "5", "1", "0.12"),
    "l": ("塑料", "DCE", "5", "1", "0.12"),
    "pp": ("聚丙烯", "DCE", "5", "1", "0.12"),
    "v": ("PVC", "DCE", "5", "1", "0.12"),
    "eg": ("乙二醇", "DCE", "10", "1", "0.13"),
    "eb": ("苯乙烯", "DCE", "5", "1", "0.14"),
    "pg": ("液化石油气", "DCE", "20", "1", "0.15"),
    "lh": ("生猪", "DCE", "16", "5", "0.15"),
    "fb": ("纤维板", "DCE", "500", "0.5", "0.20"),
    "bb": ("胶合板", "DCE", "500", "0.5", "0.20"),
    "rr": ("粳米", "DCE", "10", "1", "0.10"),
    # ---- 郑商所 ----
    "SR": ("白糖", "CZCE", "10", "1", "0.10"),
    "CF": ("棉花", "CZCE", "5", "5", "0.11"),
    "TA": ("PTA", "CZCE", "5", "2", "0.12"),
    "MA": ("甲醇", "CZCE", "10", "1", "0.13"),
    "FG": ("玻璃", "CZCE", "20", "1", "0.15"),
    "OI": ("菜油", "CZCE", "10", "1", "0.12"),
    "RM": ("菜粕", "CZCE", "10", "1", "0.12"),
    "SA": ("纯碱", "CZCE", "20", "1", "0.15"),
    "SF": ("硅铁", "CZCE", "5", "2", "0.14"),
    "SM": ("锰硅", "CZCE", "5", "2", "0.14"),
    "UR": ("尿素", "CZCE", "20", "1", "0.12"),
    "AP": ("苹果", "CZCE", "10", "1", "0.15"),
    "CJ": ("红枣", "CZCE", "5", "5", "0.15"),
    "CY": ("棉纱", "CZCE", "5", "5", "0.12"),
    "RS": ("油菜籽", "CZCE", "10", "1", "0.20"),
    "RI": ("早籼稻", "CZCE", "20", "1", "0.15"),
    "JR": ("粳稻", "CZCE", "20", "1", "0.15"),
    "LR": ("晚籼稻", "CZCE", "20", "1", "0.15"),
    "PM": ("普麦", "CZCE", "50", "1", "0.15"),
    "PX": ("对二甲苯", "CZCE", "5", "2", "0.13"),
    "SH": ("烧碱", "CZCE", "30", "1", "0.14"),
    "PF": ("短纤", "CZCE", "5", "2", "0.12"),
    "PK": ("花生", "CZCE", "5", "2", "0.12"),
    # ---- 中金所 ----
    "IF": ("沪深300股指", "CFFEX", "300", "0.2", "0.15"),
    "IH": ("上证50股指", "CFFEX", "300", "0.2", "0.15"),
    "IC": ("中证500股指", "CFFEX", "200", "0.2", "0.17"),
    "IM": ("中证1000股指", "CFFEX", "200", "0.2", "0.18"),
    "T": ("10年期国债", "CFFEX", "10000", "0.005", "0.03"),
    "TF": ("5年期国债", "CFFEX", "10000", "0.005", "0.02"),
    "TS": ("2年期国债", "CFFEX", "20000", "0.005", "0.01"),
    "TL": ("30年期国债", "CFFEX", "10000", "0.01", "0.05"),
    # ---- 广期所 ----
    "lc": ("碳酸锂", "GFEX", "1", "20", "0.20"),
    "si": ("工业硅", "GFEX", "5", "5", "0.15"),
    "ec": ("集运指数(欧线)", "INE", "50", "0.1", "0.25"),
}

_EXCHANGE_MAP = {
    "shfe": "SHFE",
    "dce": "DCE",
    "czce": "CZCE",
    "cffex": "CFFEX",
    "gfex": "GFEX",
}

# 新浪清单返回大写代码（AG/RB/TA/IF），而 registry 的大小写约定是：
# 郑商所/中金所品种用大写（TA/MA/CF/IF/IC），其余用小写（rb/ag/cu）——这里按
# 内置表命中情况归一化，未命中的按交易所推断，保证与 registry 既有品种一致。
_UPPER_EXCHANGES = {"CZCE", "CFFEX"}

_META_LC = {k.lower(): k for k in _META}


def _canonical(symbol: str, exchange: str) -> str:
    """新浪代码 → registry 规范代码（大小写与内置表/交易所约定一致）。"""
    if symbol in _META:
        return symbol
    hit = _META_LC.get(symbol.lower())
    if hit:
        return hit
    return symbol.upper() if exchange in _UPPER_EXCHANGES else symbol.lower()

# 内置表缺失时的保守默认（标 estimated——保证金偏保守，避免低估风险）
_DEFAULT_MULTIPLIER = "10"
_DEFAULT_TICK = "1"
_DEFAULT_MARGIN = "0.15"


def _fetch_symbol_list() -> list[tuple[str, str, str]]:
    """新浪主力连续列表 → [(品种代码, 交易所, 中文名)]（权威的品种覆盖范围）。"""
    import akshare as ak

    df = ak.futures_display_main_sina()
    out: list[tuple[str, str, str]] = []
    for row in df.itertuples(index=False):
        raw = str(getattr(row, "symbol", "")).strip()  # 形如 V0 / rb0 / IF0
        if not raw:
            continue
        symbol = raw[:-1] if raw.endswith("0") else raw  # 去掉连续的 0 后缀
        exchange = _EXCHANGE_MAP.get(str(getattr(row, "exchange", "")).lower(), "")
        name = str(getattr(row, "name", "")).replace("连续", "").strip()
        if symbol and exchange:
            out.append((_canonical(symbol, exchange), exchange, name))
    return out


def main() -> int:
    symbols = _fetch_symbol_list()
    # 内置表里的品种即使新浪清单没有（如广期所新品 lc/si/ec）也纳入——保证元数据可用
    listed = {s for s, _e, _n in symbols}
    for symbol in _META:
        if symbol not in listed:
            _name, exch, _m, _t, _r = _META[symbol]
            symbols.append((symbol, exch, _name))

    catalog: dict[str, dict[str, object]] = {}
    for symbol, exchange, sina_name in symbols:
        meta = _META.get(symbol)
        if meta:
            name, exch_code, multiplier, tick, margin = meta
            source = "manual"
        else:
            name, exch_code, multiplier, tick, margin = (
                sina_name or symbol,
                exchange,
                _DEFAULT_MULTIPLIER,
                _DEFAULT_TICK,
                _DEFAULT_MARGIN,
            )
            source = "estimated"
        catalog[symbol] = {
            "name": name or sina_name or symbol,
            "exchange": exch_code or exchange,
            "multiplier": multiplier,
            "tick_size": tick,
            "margin_rate": margin,
            "source": source,
        }

    out_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "futures_trading"
        / "common"
        / "instrument_catalog.json"
    )
    out_path.write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    known = sum(1 for v in catalog.values() if v["source"] == "manual")
    print(f"[catalog] 品种 {len(catalog)} 个（精确元数据 {known} / 估算 {len(catalog) - known}）-> {out_path}")
    for symbol in sorted(catalog)[:8]:
        item = catalog[symbol]
        print(f"  {symbol}: {item['name']} {item['exchange']} x{item['multiplier']} ({item['source']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
