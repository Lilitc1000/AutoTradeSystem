"""期货交易时段与交易日计算（Python 版，与前端 lib/trading_sessions.ts 对齐）。

关键约定：**夜盘属于下一个交易日**（周一 21:00 的夜盘算「周二」交易日）。
故有夜盘品种的「当日分时」必须包含**前一自然日 21:00 起**的夜盘数据——
此前按自然日零点截取会漏掉夜盘，导致列表走势与详情分时图对不上。

夜盘收盘三档：
- 21:00-23:00：多数黑色/化工/农产品
- 21:00-次日 01:00：有色金属（cu al zn pb ni sn ss ao bc ad）
- 21:00-次日 02:30：贵金属与原油（au ag sc）
无夜盘：中金所全部（IF IC IH IM T TF TS TL）、wr、ec。精确 session 另见
``TRADABLE_NO_NIGHT``（含更多无夜盘品种，仅 ``is_tradable`` 使用）。

两类时段判定，用途严格区分：
- ``in_trading_window``：**宽窗口**，只用于行情重连门控（避免休市 4097 刷屏）；
  日盘 08:55-15:05、夜盘 20:55 起延到 23:05/01:05/02:35，不处理节假日。
- ``is_tradable``：**精确 session**，供下单/PENDING 判定（F-82 A1-6a）；半开区间，
  收盘时刻本身不可下单，集合竞价归入起点，未知品种 fail-closed。
  **禁止**用 ``in_trading_window`` 替代它——后者 15:00-15:05 仍判可交易。

两套无夜盘清单**刻意分离**：``NO_NIGHT`` 冻结 ``has_night``/``in_trading_window``
既有行为；``TRADABLE_NO_NIGHT`` 是 ``is_tradable`` 的精确表，两者不再互相影响。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, time

from futures_trading.common.instrument import TradingSession

# 夜盘到次日 01:00（有色金属）
NIGHT_0100 = {"cu", "al", "zn", "pb", "ni", "sn", "ss", "ao", "bc", "ad"}
# 夜盘到次日 02:30（贵金属 + 原油）
NIGHT_0230 = {"au", "ag", "sc"}
# 宽窗口无夜盘（冻结 in_trading_window/has_night 既有行为，勿在此扩充）。
# 注意：本表不含广期所 si/lc/ps/pd/pt 等无夜盘品种，宽窗口在夜盘仍会返回 True
# （既有取舍，只影响行情重连门控）；精确 session / 收盘 closed 判定一律看
# TRADABLE_NO_NIGHT，两者不要互相替代。
NO_NIGHT = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL", "wr", "ec"}
# 中金所（09:30 开盘；集合竞价 09:25）
CFFEX = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL"}
# 中金所国债（日盘收盘 15:15，与股指 15:00 不同——C-5 修正）
CFFEX_TREASURY = {"T", "TF", "TS", "TL"}

# 精确 session 无夜盘清单（仅 is_tradable 使用；小写）。
# 郑商所 CY 棉纱有夜盘 21:00-23:00，**不在此表**。
TRADABLE_NO_NIGHT = {
    "wr",
    "ec",  # 线材、集运指数（欧线）
    "jd",
    "fb",
    "bb",
    "lh",
    "lg",  # 大商所：鸡蛋/纤维板/胶合板/生猪/原木（粳米 rr 有夜盘 21:00-23:00）
    "ur",
    "pk",
    "cj",
    "ap",
    "sf",
    "sm",
    "wh",
    "pm",
    "ri",
    "lr",
    "jr",
    "rs",  # 郑商所：尿素/花生/红枣/苹果/硅铁/锰硅/强麦/普麦/早籼稻/晚籼稻/粳稻/油菜籽
    # 广期所：工业硅/碳酸锂/多晶硅/钯/铂——官方合约交易时间只有日盘
    # 09:00-10:15、10:30-11:30、13:30-15:00，交易所未设夜盘（铂/钯上市通知
    # 广期所发〔2025〕360/362 号亦明确"暂无夜盘交易时段"，2026-11 核对官网合约页）。
    # 运行时表现为 TQ 夜盘无 tick、最后成交停在 14:59，快照 quality=closed 属预期；
    # 若交易所日后开夜盘，必须同时改本表、NIGHT_* 档位、前端时段表与固化测试。
    "si",
    "lc",
    "ps",
    "pd",
    "pt",
}
# 精确表已知商品品种（catalog 当前品种；未单列收盘档位者默认 23:00 夜盘）。
KNOWN_COMMODITY_SYMBOLS = (
    TRADABLE_NO_NIGHT
    | NIGHT_0100
    | NIGHT_0230
    | {
        # 郑商所 23:00 夜盘
        "cf",
        "cy",
        "fg",
        "ma",
        "oi",
        "pf",
        "pl",
        "pr",
        "px",
        "rm",
        "sa",
        "sh",
        "sr",
        "ta",
        # 大商所 23:00 夜盘
        "a",
        "b",
        "bz",
        "c",
        "cs",
        "eb",
        "eg",
        "i",
        "j",
        "jm",
        "l",
        "m",
        "p",
        "pg",
        "pp",
        "rr",
        "v",
        "y",
        # 能源/上期所 23:00 夜盘（sc 已在 NIGHT_0230）
        "lu",
        "nr",
        "br",
        "bu",
        "fu",
        "hc",
        "op",
        "rb",
        "ru",
        "sp",
    }
)


_NO_NIGHT_UPPER = {s.upper() for s in NO_NIGHT}
_NIGHT_0100_LOWER = {s.lower() for s in NIGHT_0100}
_NIGHT_0230_LOWER = {s.lower() for s in NIGHT_0230}
_CFFEX_LOWER = {s.lower() for s in CFFEX}
_CFFEX_TREASURY_LOWER = {s.lower() for s in CFFEX_TREASURY}
# 已知品种集合：静态表自足，模块导入不做任何 IO（不依赖 instrument_catalog.json）。
_KNOWN_SYMBOLS = _CFFEX_LOWER | KNOWN_COMMODITY_SYMBOLS

# ---- 精确 session 表（F-82 A1-6a，设计 §1A.5）----
# 集合竞价归入 session 起点：商品日盘 08:55、夜盘 20:55；CFFEX 09:25。
# 半开区间由 `_contains_half_open` 实现，收盘时刻本身不可下单。
_COMMODITY_DAY_SESSIONS = (
    TradingSession(time(8, 55), time(10, 15)),
    TradingSession(time(10, 30), time(11, 30)),
    TradingSession(time(13, 30), time(15, 0)),
)
_CFFEX_DAY_SESSIONS = (
    TradingSession(time(9, 25), time(11, 30)),
    TradingSession(time(13, 0), time(15, 0)),
)
_CFFEX_TREASURY_DAY_SESSIONS = (
    TradingSession(time(9, 25), time(11, 30)),
    TradingSession(time(13, 0), time(15, 15)),
)
_NIGHT_START = time(20, 55)
_NIGHT_END_2300 = time(23, 0)
_NIGHT_END_0100 = time(1, 0)
_NIGHT_END_0230 = time(2, 30)


def has_night(symbol: str) -> bool:
    return symbol.upper() not in _NO_NIGHT_UPPER


def in_trading_window(symbols: Iterable[str], now: datetime | None = None) -> bool:
    """是否处于「大概率有行情」的时段（用于避免休市 CTP 重连刷屏）。

    这是**宽窗口**，不处理法定节假日/临时休市：日盘 08:55-15:05，夜盘
    20:55 起按品种延到 23:05 / 次日 01:05 / 02:35。节假日仍会尝试连接，
    但至少不会整夜/整个周末每 10 秒刷 4097。
    """
    now = now or datetime.now()
    # 兼容合约代码（rb2701）与品种代码（rb）
    syms = ["".join(ch for ch in s if not ch.isdigit()) for s in symbols if s]
    minutes = now.hour * 60 + now.minute
    weekday = now.weekday()

    # 商品 + 中金所日盘（宽窗口覆盖集合竞价/收盘后回报）
    if weekday < 5 and 8 * 60 + 55 <= minutes <= 15 * 60 + 5:
        return True

    lower = {s.lower() for s in syms}
    # 23:05 后仍属延长夜盘（有色到 01:00 / 贵金属到 02:30）
    if (
        weekday < 5
        and any(has_night(s) for s in syms)
        and minutes >= 20 * 60 + 55
        and (minutes <= 23 * 60 + 5 or lower & (NIGHT_0100 | NIGHT_0230))
    ):
        return True

    # 凌晨延续：周二~周六（周一 00:00 是周日，无夜盘）
    if weekday in (1, 2, 3, 4, 5):
        if lower & NIGHT_0230 and minutes <= 2 * 60 + 35:
            return True
        if lower & NIGHT_0100 and minutes <= 1 * 60 + 5:
            return True

    return False


def static_has_night(symbol: str) -> bool:
    """宽表兜底：品种是否有夜盘（未知品种/静态 session 表缺失时使用）。

    精确判定优先 ``static_sessions``：它含 CJ 与广期所等无夜盘品种，
    与 ``day_window`` 的夜盘窗口同口径。``market.list_instruments`` 的
    ``has_night`` 已改为静态 session 判定，不再为每品种读 14 天分钟数据推断。
    """
    return has_night(symbol)


def _product_code(symbol: str) -> str:
    """合约代码 → 小写品种代码（rb2701 → rb；IF2612 → if）。"""
    return "".join(ch for ch in symbol if not ch.isdigit()).lower()


def _contains_half_open(session: TradingSession, moment: time) -> bool:
    """半开区间 ``[start, end)`` 判定；``start > end`` 表示夜盘跨午夜。

    不复用 domain ``TradingSession.contains``：它是闭区间，用于展示/回测坐标；
    下单判定必须让收盘时刻本身落在区间外（设计 §1A.5）。
    """
    if session.start <= session.end:
        return session.start <= moment < session.end
    return moment >= session.start or moment < session.end


def _static_sessions(symbol: str) -> tuple[TradingSession, ...]:
    """按品种返回精确 session；未知品种/空代码返回空元组（fail-closed）。

    数据来源仅为静态表：``instruments.sessions`` JSONB 虽已存在但当前无读写点，
    （A1-6a）不新增 DB 查询/migration，允许静态表兜底（设计 §1A.5）。
    """
    code = _product_code(symbol)
    if not code or code not in _KNOWN_SYMBOLS:
        return ()
    if code in _CFFEX_LOWER:
        if code in _CFFEX_TREASURY_LOWER:
            return _CFFEX_TREASURY_DAY_SESSIONS
        return _CFFEX_DAY_SESSIONS
    if code in TRADABLE_NO_NIGHT:
        return _COMMODITY_DAY_SESSIONS
    if code in _NIGHT_0230_LOWER:
        night_end = _NIGHT_END_0230
    elif code in _NIGHT_0100_LOWER:
        night_end = _NIGHT_END_0100
    else:
        night_end = _NIGHT_END_2300
    return (TradingSession(_NIGHT_START, night_end), *_COMMODITY_DAY_SESSIONS)


def is_tradable(symbol: str, moment: datetime) -> bool:
    """判断信号 bar 的定稿时刻能否立即下单（精确 session，半开区间）。

    语义（设计 §1A.5，Wave A1-6a）：
    - ``moment = bar.ts + interval_minutes``（bar 的结束/定稿时刻），
      使用 naive 北京本地时间，与 ``bar.ts`` 同口径；禁止 ``astimezone``/``+8``；
    - 半开区间 ``[start, end)``：收盘时刻（15:00/15:15/23:00/01:00/02:30/11:30/10:15）
      本身不可下单，因此 ``bar.ts + interval == session.end`` 的最后一根必为 ``False``，
      由上层转入 PENDING；
    - 夜盘 ``start > end`` 按跨午夜处理：``t >= start or t < end``；
    - 集合竞价归入 session 起点（商品日盘 08:55、夜盘 20:55；CFFEX 09:25）；
    - CFFEX 国债（T/TF/TS/TL）日盘收盘 15:15，股指 15:00；
    - 未知品种/空 symbol → ``False``（fail-closed，上层 PENDING + WARNING）；
    - ``moment`` 带 tzinfo → ``ValueError``（显式 fail-closed，禁止静默剥离时区）。

    本函数只读、无运行期 IO，不判断周末/节假日：节假日没有 final bar → 不会产生信号，
    PENDING 的下一可交易小节由下一根 final bar 数据驱动（设计 §1A.5）。
    兼容合约代码（``rb2701``/``IF2612``），按品种代码查表。
    """
    if moment.tzinfo is not None:
        raise ValueError("is_tradable 要求 naive 北京本地时间（moment 不得带 tzinfo）")
    sessions = _static_sessions(symbol)
    if not sessions:
        return False
    return any(_contains_half_open(session, moment.time()) for session in sessions)


def static_sessions(symbol: str) -> tuple[TradingSession, ...]:
    """公开入口：返回品种的静态精确 session（未知品种为空元组）。

    本地大周期聚合（`bar_aggregation`）按 session 边界判定桶是否结束：
    需要区分小节休息（10:15）与收盘（11:30/15:00/夜盘收盘），不能只看
    自然整点。复用 `_static_sessions`，不新增第二份时段表。
    """
    return _static_sessions(symbol)
