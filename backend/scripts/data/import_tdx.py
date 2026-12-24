#!/usr/bin/env python3
"""通达信本地数据（.lc1 分钟 / .day 日线）→ ATS Parquet 导入。

与 fetch_history.py（akshare）/ fetch_tq.py（TQSDK）的分工：
- TDX 本地导出：覆盖近两年全品种分钟线（2024-10 ~ 2026-10）；
- **day 锚定拼接**：逐日选用"日盘收盘 = 系统日线（tqsdk KQ.m）收盘"的序列
  取分钟 bar，保证分钟与日线严格对应（tqsdk 主力 = 成交量+持仓量最大，
  是行业标准口径；通达信 L8 偏当月/近月，移仓分歧日会跟不同合约）；
- 合并策略：TDX 锚定行覆盖同 ts 既有行（两者同锚日线，无偏移），
  既有行仅在 TDX 缺失的 ts 上保留（补缺）。

数据来源目录（通达信导出/客户端缓存，需先按 merge 流程合并到一处）：
    D:\\ds\\minline  1 分钟线（{市场}#{合约}.lc1）
    D:\\ds\\lday     日线（{市场}#{合约}.day）

格式（32 字节定长）：
    .lc1: u2 日期码((年-2004)*2048+月*100+日) + u2 时间码(时*60+分) + f4 OHLC
          + f4 成交额 + i4 成交量 + i4 保留
    .day: i4 日期(YYYYMMDD) + f4 OHLC + f4 成交额 + i4 成交量 + i4 保留

用法（WSL/容器内，通达信数据在 /mnt/d/ds）：
    python scripts/data/import_tdx.py --dry-run              # 只统计，不写入
    python scripts/data/import_tdx.py --intervals 1m         # 全品种 1m
    python scripts/data/import_tdx.py --symbols rb,AP --intervals 1m
    python scripts/data/import_tdx.py --src /mnt/d/new_tdxqh/vipdoc/ds

导入 1m 后，用项目自带脚本派生其余周期：
    python scripts/data/build_intervals.py
"""

from __future__ import annotations

import argparse
import bisect
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument import is_contract_of
from futures_trading.common.instrument_registry import known_symbols
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    previous_trading_day,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_COLUMNS,
    _path,
    is_import_protected_source,
    load_bars_df,
    normalize_contract_label,
)

# 通达信协议市场代码 → (交易所前缀, 品种代码大小写)
# 与 ATS 符号命名惯例（akshare/tqsdk）一致：郑商所/中金所大写，其余小写
MARKET_MAP = {
    "28": ("CZCE", "upper"),
    "29": ("DCE", "lower"),
    "30": ("SHFE", "lower"),
    "47": ("CFFEX", "upper"),
    "66": ("GFEX", "lower"),
}
SKIP_MARKETS = {"42"}  # 未归类（T001-T036/IMCI），ATS 无对应品种

LC1_DTYPE = np.dtype(
    [
        ("dcode", "<u2"),
        ("tcode", "<u2"),
        ("open", "<f4"),
        ("high", "<f4"),
        ("low", "<f4"),
        ("close", "<f4"),
        ("amount", "<f4"),
        ("volume", "<i4"),
        ("reserved", "<i4"),
    ]
)
DAY_DTYPE = np.dtype(
    [
        ("date", "<i4"),
        ("open", "<f4"),
        ("high", "<f4"),
        ("low", "<f4"),
        ("close", "<f4"),
        ("amount", "<f4"),
        ("volume", "<i4"),
        ("reserved", "<i4"),
    ]
)

STEM_RE = re.compile(r"^(?P<market>\d+)#(?P<code>.+)$")
LETTERS_RE = re.compile(r"^(?P<letters>[A-Z]+)(?P<rest>.*)$")

INTERVAL_MINUTES = {"1m": 1, "day": 1440}


def normalize_contract_tag(value: str) -> str:
    """TDX 文件名/序列名 → 规范化 contract 标签（P2-12）。

    统一走 ``parquet_store.normalize_contract_label``（小写，如 RB2701→rb2701）；
    L7/L8 连续码保留 L 标识（RBL8→rbl8），不做任何“伪造成真实合约”的转换，
    是否可交易仍由 is_contract_of 判定。
    """
    return normalize_contract_label(value)


def parse_stem(stem: str) -> tuple[str, str, str] | None:
    """文件名 → (市场代码, 品种, 类型)。类型：specific/continuous/other。"""
    m = STEM_RE.match(stem)
    if not m:
        return None
    market, code = m.group("market"), m.group("code")
    if market in SKIP_MARKETS:
        return None
    cm = LETTERS_RE.match(code)
    letters, rest = cm.group("letters"), cm.group("rest")
    if re.fullmatch(r"\d{4}", rest):
        return market, letters, "specific"
    if re.fullmatch(r"\d+", rest) and letters.endswith("L") and len(letters) > 1:
        return market, letters[:-1], "continuous"
    return market, letters, "other"


def to_symbol(market: str, product: str) -> str:
    """TDX 品种 → ATS 符号（按交易所决定大小写）。"""
    _, case = MARKET_MAP[market]
    return product.upper() if case == "upper" else product.lower()


def decode_lc1(path: Path) -> pd.DataFrame:
    arr = np.fromfile(path, dtype=LC1_DTYPE)
    if arr.size == 0:
        return pd.DataFrame()
    d = arr["dcode"].astype(np.int64)
    y, r = divmod(d, 2048)
    m, dd = divmod(r, 100)
    t = arr["tcode"].astype(np.int64)
    ts = pd.to_datetime(
        {
            "year": y + 2004,
            "month": m,
            "day": dd,
            "hour": t // 60,
            "minute": t % 60,
        }
    )
    return pd.DataFrame(
        {
            "ts": ts,
            "open": arr["open"].astype(np.float64),
            "high": arr["high"].astype(np.float64),
            "low": arr["low"].astype(np.float64),
            "close": arr["close"].astype(np.float64),
            "volume": arr["volume"].astype(np.float64),
        }
    )


def decode_day(path: Path) -> pd.DataFrame:
    arr = np.fromfile(path, dtype=DAY_DTYPE)
    if arr.size == 0:
        return pd.DataFrame()
    ts = pd.to_datetime(arr["date"].astype(str), format="%Y%m%d")
    return pd.DataFrame(
        {
            "ts": ts,
            "open": arr["open"].astype(np.float64),
            "high": arr["high"].astype(np.float64),
            "low": arr["low"].astype(np.float64),
            "close": arr["close"].astype(np.float64),
            "volume": arr["volume"].astype(np.float64),
            "open_interest": np.nan,  # 日线文件无持仓量
        }
    )


def pick_daily_main(merged: pd.DataFrame) -> pd.DataFrame:
    """按日选成交量最大的合约（与 fetch_minute_deep._pick_daily_main 同逻辑）。

    主力切换是干净的日界硬切换，避免相邻交割月 bar 交错抖动。
    """
    work = merged.copy()
    work["_date"] = work["ts"].dt.date
    vol = work.groupby(["_date", "contract"])["volume"].sum()
    main = vol.groupby(level="_date").idxmax().map(lambda pair: pair[1])
    work["_main"] = work["_date"].map(main)
    out = work[work["contract"] == work["_main"]].copy()
    return out.drop(columns=["_date", "_main"])


def build_symbol(src: Path, symbol: str, interval: str, tdx_symbol: str) -> pd.DataFrame | None:
    """构建单个品种的 TDX 序列（主力连续拼接）。"""
    sub = "minline" if interval == "1m" else "lday"
    ext = ".lc1" if interval == "1m" else ".day"
    directory = src / sub
    if not directory.exists():
        return None
    decode = decode_lc1 if interval == "1m" else decode_day
    # 注意：通达信文件名里的品种码一律大写（如 30#RB2701.lc1），
    # 而 ATS 符号按交易所有大小写之分——glob 用大写，符号映射另做。
    #
    # 数据来源分两类，覆盖区间互补：
    #  - specific（如 RB2701）：真实合约，按日选成交量最大者拼主力（contract 可追溯），
    #    但只有当前挂牌合约，早期（约 2025-11 之前）没有数据；
    #  - continuous（L7/L8/L9，通达信主力连续）：覆盖完整两年，用于填补早期缺口。
    specific: list[tuple[str, Path]] = []
    continuous: list[tuple[str, Path]] = []
    # glob 的前缀匹配会把同前缀的其他品种也捞进来（如 47#T* 命中 TF/TL/TS，
    # 29#P* 命中 PG/PP），故解析后必须按"解析出的品种 == 目标品种"精确过滤。
    want = tdx_symbol.upper()
    for market in MARKET_MAP:
        for p in directory.glob(f"{market}#{want}*{ext}"):
            info = parse_stem(p.stem)
            if not info or info[1].upper() != want:
                continue
            name = p.stem.split("#")[1]
            if info[2] == "specific":
                specific.append((name, p))
            elif info[2] == "continuous":
                continuous.append((name, p))
    if not specific and not continuous:
        return None

    frames_specific = []
    for contract, p in sorted(specific):
        try:
            df = decode(p)
        except Exception:  # noqa: BLE001 - 个别 TDX 文件损坏时跳过，继续导入其它文件
            continue
        if df.empty:
            continue
        df["contract"] = normalize_contract_tag(contract)
        frames_specific.append(df)

    # 主力连续优先取通达信 L 系列，且 **L8 为首选**：
    # 实测 L8 的日盘收盘与系统现有 TQSDK 真主力（KQ.m）吻合率 97~100%
    # （rb/AP/cu/i/T/m/TA 均 100%），而 L7 仅 0~69%——用 L8 才能与
    # 既有数据零基准偏移。L 系列自身完成换约，序列内部无虚假跳变。
    #
    # 具体合约拼接仅用于填补 L 系列都没有的日期（实测几乎没有）：
    # 早期真实主力合约（如 AP2601）并未作为具体合约导出，若用具体合约
    # 拼接早段，会选到当时刚挂牌的非主力合约（实测 AP 出现 13.7% 假跳变）。
    out = pd.DataFrame()
    if continuous:
        order = {"8": 0, "9": 1, "7": 2}
        for name, p in sorted(continuous, key=lambda x: (order.get(x[0][-1], 3), x[0])):
            try:
                df = decode(p)
            except Exception:  # noqa: BLE001 - 个别主力连续文件损坏时跳过，继续拼接其它文件
                continue
            if df.empty:
                continue
            df["contract"] = normalize_contract_tag(name)
            if out.empty:
                out = df
            else:
                have = set(out["ts"])
                add = df[~df["ts"].isin(have)]
                if not add.empty:
                    out = pd.concat([out, add], ignore_index=True)

    if frames_specific:
        stitched = pick_daily_main(pd.concat(frames_specific, ignore_index=True))
        if out.empty:
            out = stitched
        else:
            have = set(out["ts"])
            add = stitched[~stitched["ts"].isin(have)]
            if not add.empty:
                out = pd.concat([out, add], ignore_index=True)

    if out.empty:
        return None
    out = out.drop_duplicates(subset=["ts"], keep="first").sort_values("ts")
    if interval == "1m":
        # 时间约定归一（与锚定路径一致）：夜盘 bar 移回前一交易日自然日 +
        # END→START 戳。日线路径无盘中时间，无需处理。
        calendar = sorted(out["ts"].dt.normalize().dt.date.unique())
        out = normalize_tdx_time(out, calendar)
    out["symbol"] = symbol
    out["interval_minutes"] = INTERVAL_MINUTES[interval]
    out["source"] = "tdx"  # CTP-B：TDX 生成行明确来源；旧 Parquet 缺列按 legacy 读
    if "open_interest" not in out.columns:
        out["open_interest"] = None
    # series（实际价格来源序列）：TDX 每行价格就来自它自己的 contract
    # （L8/L9/L7 连续码或具体合约），因此 series=contract。
    out["series"] = out["contract"]
    return out.reindex(columns=BAR_COLUMNS).reset_index(drop=True)


def norm_contract(value: str) -> str:
    """合约名归一化：'SHFE.rb2701'/'rb2701' → 'RB2701'（与 TDX 文件名对齐）。"""
    m = re.search(r"([A-Za-z]+)(\d{3,4})$", str(value).strip())
    return f"{m.group(1).upper()}{m.group(2)}" if m else str(value).strip().upper()


def normalize_tdx_time(df: pd.DataFrame, calendar: list) -> pd.DataFrame:
    """TDX 时间约定 → tqsdk 自然时间约定（就地修改并返回）。

    1. TDX 分钟戳是 bar 的**结束**时刻（如 15:00 = 14:59~15:00 那一分钟），
       tqsdk 是**开始**时刻（同一分钟戳 14:59）——统一减 1 分钟对齐，
       否则与 tqsdk 实时数据错位一分钟，合并时整段丢失/重复；
    2. TDX 把**夜盘 bar 归属到交易日日期**（周五夜盘 21:01~23:00 存在交易日
       周一的文件里），tqsdk 用自然时间（周五夜盘 = 周五 21:00）——
       21:00 后的 bar 移回前一交易日自然日，否则时序错乱且与实时数据撞时间戳。
    3. 同属交易日日期但发生在凌晨（00:00~07:59）的 bar 也必须移回自然日：
       周一交易日的凌晨 bar 实际是周五夜盘跨零点（周六 00:00~02:30），
       不移回会写入未来日期 11-09，污染 1m 并让 day/1m 对不上（F-91）。
       目标自然日 = 前一个交易日日期 + 1 天（跨周末时即周六凌晨）；
       序列截断（calendar 不含前一交易日）时，night/dawn 都按最近工作日兜底。

    顺序约束（2026-11 事故）：必须**先按原始 END 时间戳归属自然日，最后再统一
    减 1 分钟**。若先减 1 分钟，交易日 00:00 END 会变成前一日 23:59，随后被
    night(hour>=21) 误判为“交易日 21 点夜盘”，再往前推一个交易日——每天
    00:00 的 bar 被写到前前一日 23:59，目标日反而保留旧脏行（ag 2026-02-04
    23:59、sc 2026-03-02 23:59 单根异常即此因）。

    日线不经过本函数（调用方只在 1m 路径调用），不受影响。
    """
    df = df.copy()
    df["ts"] = pd.to_datetime(df["ts"])
    hour = df["ts"].dt.hour
    night = hour >= 21
    dawn = hour < 8  # 交易日日期下的凌晨 bar（F-91）
    if (night.any() or dawn.any()) and calendar:
        cal = sorted(calendar)
        # night：目标日 = 前一交易日；dawn：目标日 = 前一交易日 + 1 天（跨零点后的自然日）
        for mask, day_shift in ((night, 0), (dawn, 1)):
            if not mask.any():
                continue
            dates = df.loc[mask, "ts"].dt.normalize().dt.date
            mapped: dict = {}
            for d in dates.unique():
                i = bisect.bisect_left(cal, d)
                # 序列截断/单日数据取不到前一交易日：用交易日历回退（跨周末/长假正确）
                prev = cal[i - 1] if i > 0 else previous_trading_day(d)
                mapped[d] = prev + timedelta(days=day_shift)
            if not mapped:
                continue
            new_date = [mapped.get(d, d) for d in dates]
            ts = df.loc[mask, "ts"]
            df.loc[mask, "ts"] = pd.to_datetime(new_date) + pd.to_timedelta(
                ts.dt.hour * 3600 + ts.dt.minute * 60 + ts.dt.second,
                unit="s",
            )
    # END→START 统一减 1 分钟（放在日期归属之后，见上方顺序约束）
    df["ts"] = df["ts"] - pd.Timedelta(minutes=1)
    return df


def collect_candidates(src: Path, tdx_symbol: str, interval: str) -> dict[str, pd.DataFrame]:
    """解码品种全部候选序列（具体合约 + L0~L9 连续），返回 {序列名: df}。

    day 锚定拼接需要完整候选池：主力定义分歧日（tqsdk 按成交量+持仓量最大、
    通达信 L8 偏近月，如中金所季度移仓期）只有换用其他序列才能与日线对齐。
    """
    sub = "minline" if interval == "1m" else "lday"
    ext = ".lc1" if interval == "1m" else ".day"
    directory = src / sub
    if not directory.exists():
        return {}
    decode = decode_lc1 if interval == "1m" else decode_day
    want = tdx_symbol.upper()
    out: dict[str, pd.DataFrame] = {}
    for market in MARKET_MAP:
        # glob 前缀会把同前缀品种捞进来（47#T* → TF/TL/TS），解析后精确过滤
        for p in sorted(directory.glob(f"{market}#{want}*{ext}")):
            info = parse_stem(p.stem)
            if not info or info[1].upper() != want or info[2] == "other":
                continue
            name = p.stem.split("#")[1]
            try:
                df = decode(p)
            except Exception:  # noqa: BLE001 - 个别 TDX 文件损坏时跳过，不影响候选收集
                continue
            if df.empty:
                continue
            df["contract"] = normalize_contract_tag(name)
            out[name] = df
    return out


def day_session_close(df: pd.DataFrame) -> dict:
    """日盘（08:00~20:59，含国债 15:15 收盘）每日收盘：{交易日: close}。

    分组键是归一化前交易日 `_td`（不是自然日 `ts.dt.date`）——周一凌晨 bar 的
    自然日已移回周六，只有按交易日分组才能与 day 层锚定键对齐。凌晨 bar
    （<08:00）必须排除，否则缺日盘的交易日会拿夜盘收盘冒充日盘收盘。
    """
    hour = df["ts"].dt.hour
    ds = df[(hour >= 8) & (hour < 21)].sort_values("ts")
    return {d: float(v) for d, v in ds.groupby("_td")["close"].last().items()}


# 连续序列在 day 锚定价格匹配中的优先级：L8（主连）> L9 > 真实合约 > L7。
# L7 是次主力连续，与系统日线（KQ.m 主力口径）在换月窗口会跟随不同合约；
# 实测 ec 在 2025-02-26/05-13/2026-01-08/03-26 等换月分歧日 L7 与 day 收盘
# 相差 27~36%，一旦被选中会污染 1m 及全部聚合周期。因此 L7 不得凭“收盘
# 更接近”或“L8 缺该日”直接胜出：前者由本优先级压制，后者要求 L7 必须
# 通过 day 收盘匹配（<=0.2%），否则宁可该日无数据（unmatched）。
_CONTINUOUS_RANK = {"L8": 0, "L9": 1}
_L7_RANK = 9
_REAL_CONTRACT_RANK = 2
_PRICE_MATCH_TOLERANCE = 0.002


def _series_rank(name: str) -> int:
    """候选序列优先级（数值越小越优先）：L8 > L9 > 真实合约 > L7。"""
    upper = name.upper()
    suffix = upper[-2:]
    if suffix in _CONTINUOUS_RANK:
        return _CONTINUOUS_RANK[suffix]
    if suffix == "L7":
        return _L7_RANK
    return _REAL_CONTRACT_RANK


def build_symbol_anchored(
    src: Path, symbol: str, tdx_prod: str, day_df: pd.DataFrame
) -> tuple[pd.DataFrame | None, dict]:
    """day 锚定拼接 1m 分钟线：逐日选"日盘收盘 = day 层收盘"的序列取 bar。

    依据：tqsdk 主力规则为成交量+持仓量最大（信易科技官方确认，行业标准），
    系统日线（KQ.m）即此口径且带逐日 contract；通达信 L8 偏当月/近月，
    中金所季度移仓期等场合会跟不同合约。以日线为锚逐日选源，保证
    分钟与日线严格对应（日线最高价必能在分钟 bar 中找到）。

    选择顺序（每个交易日）：
      1. day 层点名的**真实具体合约**（连续码 L7/L8/L9 不算点名，若在候选池
         且收盘匹配 <=0.2%）；
      2. 日盘收盘匹配 <=0.2% 的候选中按 L8 > L9 > 真实合约 > L7 择优
         （同一优先级再比价格差）——L7 即使更接近也不能挤掉 L8；
      3. 兜底 L8 > L9 > L7；其中 L7 必须通过 day 收盘匹配（<=0.2%），
         否则不选（unmatched），避免次主力序列污染主力分钟。
    """
    candidates = collect_candidates(src, tdx_prod, "1m")
    if not candidates:
        return None, {}
    # 分组键必须是**归一化前的 TDX 交易日**（`_td`），不能是归一化后的自然日：
    # normalize_tdx_time 会把周一交易日的夜盘移回周五、凌晨移回周六，
    # 若按自然日分组，这些 bar 会落到 day 层没有的日期，被 anchor/fallback
    # 全部漏掉（F-91 回归：默认 day 锚定导入静默丢周一凌晨 90~150 根/周/品种）。
    # ts 仍保留归一化后的自然时间（tqsdk START 约定），`_td` 只作内部归属键。
    for df in candidates.values():
        df["_td"] = pd.to_datetime(df["ts"]).dt.date
    calendar = sorted({d for df in candidates.values() for d in df["_td"].unique()})
    # 时间约定归一（END→START 戳、夜盘回归自然日）后再做锚定
    candidates = {n: normalize_tdx_time(df, calendar) for n, df in candidates.items()}
    closes = {name: day_session_close(df) for name, df in candidates.items()}
    bars_by_date: dict[str, dict] = {}
    for name, df in candidates.items():
        # 按交易日整组取 bar：夜盘/凌晨/日盘同属一个交易日，换月日也只会
        # 取到锚定 pick 自身的 bar，contract 不会串到其它序列。
        bars_by_date[name] = {d: g for d, g in df.groupby("_td")}

    day = day_df.copy()
    day["ts"] = pd.to_datetime(day["ts"])
    day["_td"] = day["ts"].dt.date
    anchor_close = day.set_index("_td")["close"].to_dict()
    anchor_contract = (
        {d: norm_contract(v) for d, v in day.set_index("_td")["contract"].items()} if "contract" in day.columns else {}
    )

    parts: list[pd.DataFrame] = []
    stats = {"by_contract": 0, "by_price": 0, "fallback": 0, "unmatched": 0, "no_day_anchor": 0}
    built_dates: set = set()
    for d, dclose in anchor_close.items():
        pick = None
        prefer = anchor_contract.get(d)
        # 1) day 层点名的真实具体合约。连续码（ECL8 等）只是主连标签，不是
        #    可交易合约，也不能作为“day 点名”直接采信——否则 day 层 contract
        #    一旦写成 L7，就会把次主力序列当成主力（ec 换月分歧日 ECL7 事故）。
        if prefer and prefer in candidates and is_contract_of(symbol, prefer):
            c = closes[prefer].get(d)
            if c is not None and abs(c - dclose) / dclose <= _PRICE_MATCH_TOLERANCE:
                pick = prefer
                stats["by_contract"] += 1
        # 2) 日盘收盘匹配的候选中按 L8 > L9 > 真实合约 > L7 择优（价格差次之）
        best: tuple[str, float] | None = None
        if pick is None:
            matches: list[tuple[str, float]] = []
            for name, cl in closes.items():
                c = cl.get(d)
                if c is None:
                    continue
                diff = abs(c - dclose) / dclose
                if best is None or diff < best[1]:
                    best = (name, diff)
                if diff <= _PRICE_MATCH_TOLERANCE:
                    matches.append((name, diff))
            if matches:
                pick = min(matches, key=lambda item: (_series_rank(item[0]), item[1]))[0]
                stats["by_price"] += 1
        # 3) 兜底：L8 > L9 > L7；L7 必须通过 day 收盘匹配，否则宁可缺该日
        if pick is None:
            for suffix in ("L8", "L9", "L7"):
                hit = next(
                    (n for n in candidates if n.upper().endswith(suffix) and d in closes[n]),
                    None,
                )
                if not hit:
                    continue
                if suffix == "L7":
                    c = closes[hit].get(d)
                    if c is None or abs(c - dclose) / dclose > _PRICE_MATCH_TOLERANCE:
                        continue  # 次主力与 day 口径不符，不用它污染主力分钟
                pick = hit
                break
            if pick is None and best is not None and best[1] <= _PRICE_MATCH_TOLERANCE:
                pick = best[0]
            if pick is None:
                stats["unmatched"] += 1
                continue
            stats["fallback"] += 1
        parts.append(bars_by_date[pick][d])
        built_dates.add(d)

    # day 层未覆盖的日期（fetch 挂起/延迟导致 day 陈旧时）不能丢：
    # 按兜底顺序 L8>L9>L7 取 bar，保证最近交易日不因 day 层滞后而缺失；
    # 待 fetch 更新 day 层后，下次导入会以锚定行覆盖（自愈）。
    # 只处理 day 层确实没有的日期：day 层已覆盖但锚定失败（unmatched）的日期
    # 必须保持缺失，不能再由这里用 L7 补回——否则上面的 L7 价格校验形同虚设
    # （ec 换月分歧日 ECL7 事故的另一条进入路径）。
    fallback_series = [n for suf in ("L8", "L9", "L7") for n in candidates if n.endswith(suf)]
    for d in sorted(calendar):
        if d in built_dates or d in anchor_close:
            continue
        pick = next((n for n in fallback_series if d in bars_by_date.get(n, {})), None)
        if pick is None:
            continue
        parts.append(bars_by_date[pick][d])
        built_dates.add(d)
        stats["no_day_anchor"] += 1

    if not parts:
        return None, stats
    out = pd.concat(parts, ignore_index=True)
    out = out.drop_duplicates(subset=["ts"], keep="first").sort_values("ts")
    out["symbol"] = symbol
    out["interval_minutes"] = INTERVAL_MINUTES["1m"]
    out["open_interest"] = None  # TDX 分钟格式无持仓量字段
    out["source"] = "tdx"  # CTP-B：TDX 生成行明确来源；旧 Parquet 缺列按 legacy 读
    # series（实际价格来源序列）：TDX 每行价格来自其 contract（L8/L9/L7 或具体合约）。
    out["series"] = out["contract"]
    return out.reindex(columns=BAR_COLUMNS).reset_index(drop=True), stats


def save_bars_atomic(df: pd.DataFrame, symbol: str, interval: str) -> Path:
    """等价于 parquet_store.save_bars，但先写临时文件再 os.replace 原子替换。

    原因：data/bars 下部分 parquet 由容器以 root 创建（属主 root），以普通用户
    直接 to_parquet 覆盖会 PermissionError；而目录属主是本用户，os.replace
    （依赖目录写权限）可以替换掉属主不同的旧文件。同时避免写一半中断留坏文件。
    """
    path = _path(symbol, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for col in BAR_COLUMNS:
        if col not in out.columns:
            # 旧合并行（无 source 列的既有 Parquet）保持缺省 → 读取时按 legacy；
            # TDX 新行由 build_symbol / build_symbol_anchored 显式写 source=tdx。
            out[col] = None
    out = out[BAR_COLUMNS]
    tmp = path.with_name(path.name + ".tmpimport")
    out.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    return path


def merge_fill_only(new: pd.DataFrame, symbol: str, interval: str) -> tuple[pd.DataFrame, int, int]:
    """以 TDX（day 锚定拼接）为主合并：TDX 有数据的 ts 覆盖，缺失处保留现有行。

    TDX 行已逐日锚定日线（与 tqsdk KQ.m 同基准），覆盖既有行不会引入偏移；
    既有行（tqsdk 实时段与其余历史）仅在 TDX 缺失的 ts 上保留（补缺）。
    """
    new["ts"] = pd.to_datetime(new["ts"])
    existing = load_bars_df(symbol, interval)
    if existing is None or existing.empty:
        return new, len(new), 0
    existing["ts"] = pd.to_datetime(existing["ts"])
    # 来源优先级 ctp > tq > tdx > legacy：已有 TQ/CTP 行不得被 TDX 覆盖。
    # 其余（缺失/legacy/tdx/tick）仍由新 TDX 行补齐或替换。
    new_df = new.copy()
    if "source" in existing.columns:
        protected = {
            pd.Timestamp(ts)
            for ts, src in zip(existing["ts"], existing["source"], strict=True)
            if is_import_protected_source(src)
        }
        new_ts = pd.to_datetime(new_df["ts"])
        new_df = new_df.loc[~new_ts.isin(protected)]
    # 先放既有受保护行，再放允许覆盖的新行；未受保护旧行被新行替换。
    combined = (
        pd.concat([existing, new_df], ignore_index=True)
        .sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .sort_values("ts")
        .reset_index(drop=True)
    )
    return combined, len(new), len(combined) - len(existing)


def main() -> int:
    parser = argparse.ArgumentParser(description="通达信本地数据 → ATS Parquet（fill-only）")
    parser.add_argument("--src", default="/mnt/d/ds", help="通达信数据根目录")
    parser.add_argument("--symbols", default="", help="逗号分隔 ATS 品种（默认全部）")
    parser.add_argument("--intervals", default="1m", help="逗号分隔：1m,day")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写入")
    parser.add_argument(
        "--no-anchor",
        action="store_true",
        help="禁用 day 锚定拼接（默认开启：逐日按日线收盘选分钟来源）",
    )
    parser.add_argument(
        "--full-replace",
        action="store_true",
        help="整文件替换（不与现有合并）——时间约定修正后重建时必须使用，避免残留旧戳",
    )
    args = parser.parse_args()

    src = Path(args.src)
    if not src.exists():
        print(f"[错误] 数据目录不存在: {src}")
        return 2

    known = set(known_symbols())
    # 目录里出现的 TDX 品种 → ATS 符号
    found: dict[str, str] = {}
    for sub, ext in (("minline", ".lc1"), ("lday", ".day")):
        d = src / sub
        if not d.exists():
            continue
        for p in d.glob(f"*{ext}"):
            info = parse_stem(p.stem)
            if not info:
                continue
            market, prod, kind = info
            sym = to_symbol(market, prod)
            found[prod] = sym
    missing = sorted({v for v in found.values()} - known)
    if missing:
        print(f"[提示] TDX 品种在 ATS 无对应符号（跳过）: {' '.join(missing)}")

    if args.symbols:
        wanted = {s.strip() for s in args.symbols.split(",") if s.strip()}
    else:
        wanted = {v for v in found.values()} & known

    intervals = [i for i in args.intervals.split(",") if i in INTERVAL_MINUTES]
    if not intervals:
        print(f"[错误] 周期无效，可选: {','.join(INTERVAL_MINUTES)}")
        return 2

    total_added = total_new = 0
    for sym in sorted(wanted):
        tdx_prod = next((k for k, v in found.items() if v == sym), None)
        if tdx_prod is None:
            continue
        for interval in intervals:
            try:
                stats = None
                if interval == "1m" and not args.no_anchor:
                    # day 锚定：逐日按日线收盘选分钟来源，保证分钟与日线对应
                    day_df = load_bars_df(sym, "day")
                    if day_df is not None and not day_df.empty:
                        df, stats = build_symbol_anchored(src, sym, tdx_prod, day_df)
                    else:
                        df = build_symbol(src, sym, interval, tdx_prod)
                else:
                    df = build_symbol(src, sym, interval, tdx_prod)
            except TradingCalendarError as exc:
                print(f"[错误] 交易日历不可用：{exc}", flush=True)
                return 1
            except Exception as exc:  # noqa: BLE001 - 单品种导入失败记录后跳过，继续其余品种
                print(f"  [跳过] {sym} {interval}: {str(exc)[:60]}")
                continue
            if df is None or df.empty:
                continue
            if args.full_replace:
                # 整文件替换：旧 1m 内含错戳残留（END/START 混存、夜盘错日），不可合并
                combined, n_new, n_added = df, len(df), len(df)
            else:
                combined, n_new, n_added = merge_fill_only(df, sym, interval)
            total_new += n_new
            total_added += n_added
            span = f"{df['ts'].min():%Y-%m-%d} ~ {df['ts'].max():%Y-%m-%d}"
            action = "（dry-run 未写入）" if args.dry_run else f"→ {len(combined)} 根"
            extra = ""
            if stats:
                extra = (
                    f" [锚定: 按合约{stats['by_contract']}天/按价{stats['by_price']}天"
                    f"/兜底{stats['fallback']}天/无源{stats['unmatched']}天]"
                )
            print(f"  {sym} {interval}: TDX {n_new} 根 ({span}), 新增补齐 {n_added} 根 {action}{extra}")
            if not args.dry_run:
                save_bars_atomic(combined, sym, interval)

    print(f"[完成] TDX 序列 {total_new} 根, 实际补齐 {total_added} 根{'（dry-run）' if args.dry_run else ''}")
    if not args.dry_run:
        print("提示：1m 导入后运行 scripts/data/build_intervals.py 派生 3m/5m/15m/30m/60m/4h")
    return 0


if __name__ == "__main__":
    sys.exit(main())
