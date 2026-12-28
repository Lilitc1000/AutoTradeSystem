"""历史行情 Parquet 存储。

决策（设计文档补充）：bar 数据量大（分钟级百万行/品种），不适合进 PG——
按 symbol × interval 存 Parquet 文件（data/bars/{interval}/{symbol}.parquet，
gitignore）。PG 只存回测任务与结果（backtest_runs / backtest_trades）。

P1 扩展：
- append_bars：实时 bar 增量落盘（ts 去重）——分钟历史的实时来源
  （akshare 分钟线接口已失效，分钟数据由 CTP 实时积累）；
- resample_bars：分钟周期重采样（1m→3m/5m/15m/30m/60m/4h）——K 线
  多周期由 min1 派生，不为每个周期单独存文件。
"""

from __future__ import annotations

import fcntl
import logging
import os
import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

import pandas as pd

from ....common.contract_key import contract_key
from ....common.market_data_dto import Bar
from ....common.types import ZERO, Price, Quantity

logger = logging.getLogger(__name__)

DATA_ROOT = Path(__file__).resolve().parents[5] / "data"  # backend/data
# 行情 Parquet 的 contract 标签只有一种规范大小写——小写
# （如 RB2701→rb2701、RBL8→rbl8、KQ.m@CFFEX.IF→kq.m@cffex.if）。
# 所有写入入口与历史数据修复脚本必须复用 normalize_contract_label，
# 禁止各脚本自行 upper()/lower() 造成混存。
CONTRACT_CANONICAL_CASE = "lower"
# CTP-B（2026-11-22）：bar 来源列。只允许实时/离线明确来源；旧文件缺列按
# ``legacy`` 读（见 normalize_bar_source），不重写历史行。
# tick 末根（2026-12-11）：``tick`` 是唯一允许落盘的 provisional 终态（session
# 末根 1m 及其派生桶），读端一律映射 provisional=True；定稿来源可覆盖 tick。
BAR_SOURCE_LEGACY = "legacy"
BAR_SOURCE_TICK = "tick"
BAR_SOURCE_TQ = "tq"
BAR_SOURCE_CTP = "ctp"
BAR_SOURCE_TDX = "tdx"
BAR_SOURCES = frozenset({"ctp", "tq", "tdx", BAR_SOURCE_TICK})
# 来源优先级：ctp > tq > tdx > legacy。TDX/ExHq 离线导入不得覆盖已有 TQ/CTP
# 行（同 ts 的 TQ 实时/回补是更高权威）；TQ 定稿可覆盖 tick/tdx/legacy，
# 使 TDX 先落盘或 TQ 迟到时仍以 TQ 为准，避免按到达顺序混源。
BAR_IMPORT_PROTECTED = frozenset({BAR_SOURCE_TQ, BAR_SOURCE_CTP})
BAR_TQ_OVERWRITE = frozenset({BAR_SOURCE_TICK, BAR_SOURCE_TDX, BAR_SOURCE_LEGACY})
BAR_OVERWRITE_ALLOWED = BAR_SOURCES | frozenset({BAR_SOURCE_LEGACY})


def is_import_protected_source(value: object) -> bool:
    """TDX/ExHq 离线导入是否不得覆盖该已有 source（tq/ctp）。"""
    return normalize_bar_source(value) in BAR_IMPORT_PROTECTED


BAR_COLUMNS = [
    "symbol",
    "interval_minutes",
    "ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    # series：实际价格来源序列（bar 的价格从哪条序列来，如 rb2701/rbl8/rb888）。
    # contract：真实合约/已确认身份（部分来源只能给标签，不保证与价格同源）。
    # 二者分离落库，不用 contract 伪造 series。
    "series",
    "contract",
    "source",  # ctp|tq|tdx|tick；旧文件缺列/NaN 按 legacy 读
]


def _path(symbol: str, interval: str) -> Path:
    safe = symbol.replace("/", "_")
    return DATA_ROOT / "bars" / interval / f"{safe}.parquet"


def _lock_path(path: Path) -> Path:
    """独立锁文件路径（不能锁 parquet inode：``os.replace`` 会换 inode）。"""
    return path.with_name(f".{path.name}.lock")


# 当前线程已持有的锁路径：flock 对同一进程的不同 open fd 仍互斥，同一线程
# 嵌套获取同一路径会等待自己而死锁，用 thread-local 在进入前 fail-fast。
_HELD_LOCKS = threading.local()


def _held_lock_paths() -> set[str]:
    held = getattr(_HELD_LOCKS, "paths", None)
    if held is None:
        held = set()
        _HELD_LOCKS.paths = held
    return held


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """per-file 跨进程排他锁（``flock``），覆盖读-改-写全程。

    锁对象是独立的 ``.<file>.lock`` 文件，而不是 parquet 本身：写入走
    ``tmp + os.replace``，parquet inode 每次都会变，锁 inode 等于没锁。
    进程崩溃时内核自动释放，无需清理。追加与整文件覆盖共用同一把锁，
    保证末根补拉 / tq_stream / build / backfill 对同一文件串行。

    ``flock`` 绑定 open file description，同一进程内不同 fd 之间仍然
    互斥（不是进程级可重入锁）；因此同一线程嵌套获取同一路径会自死锁，
    这里检测到重入直接抛 ``RuntimeError`` 暴露调用错误。
    """
    lock_path = _lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    identity = str(lock_path.resolve())
    held = _held_lock_paths()
    if identity in held:
        raise RuntimeError(f"重复获取同一文件锁（嵌套调用会自死锁）：{lock_path}")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    except PermissionError:
        # 锁文件可能由其它用户（如 app 容器 root）创建且只读；flock 不要求
        # 写权限，用只读 fd 仍可取得独占锁，避免 1000 用户无法补根。
        fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.add(identity)
        try:
            yield
        finally:
            held.discard(identity)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def normalize_bar_source(value: object) -> str:
    """bar 来源 → 受控值（CTP-B）。

    ``ctp|tq|tdx|tick`` 是合法来源；None/NaN/空串/其它值一律按 ``legacy``
    （旧文件缺列、历史行、无来源上下文）读取。写入端只接受合法来源（见
    ``append_bars``），不允许把 ``legacy`` 写进新行。
    """
    if value is None:
        return BAR_SOURCE_LEGACY
    try:
        if pd.isna(value):
            return BAR_SOURCE_LEGACY
    except (TypeError, ValueError):
        pass
    text = str(value).strip().lower()
    return text if text in BAR_SOURCES else BAR_SOURCE_LEGACY


def normalize_contract_label(value: object) -> str:
    """contract 标签 → 统一规范（小写字符串，P2/F-105）。

    None/空值返回空串；只做 strip + lower，不改变 L7/L8 连续码标识，
    也不把连续码伪造成可交易真实合约。实现统一在
    ``futures_trading.common.contract_key``（与回测/管线同一份）。
    """
    return contract_key(value)


def _normalize_label_column(values: pd.Series) -> pd.Series:
    """写入前只归一字符串标签（contract/series）；None/NaN 保持原值。

    ``Bar.contract`` 在领域层仍可保留 registry 形式（如 CZCE ``TA505``）；
    Parquet 只保存身份键形式的小写标签。旧文件缺列补出的 None 不伪造值。
    """
    return values.map(lambda value: normalize_contract_label(value) if isinstance(value, str) else value)


def save_bars(df: pd.DataFrame, symbol: str, interval: str) -> Path:
    """保存（覆盖）一个品种的 bar 数据——原子写入。

    为什么要走临时文件（而不是直接 to_parquet 到目标路径）：
    1. 属主不一致：data/bars 下若有历史遗留的 root 属主文件（早期以 root 跑过
       maintenance 容器），普通用户直接覆盖会 PermissionError。改为写临时文件
       再 os.replace——替换只依赖**目录**写权限（目录属主正常），可跨属主替换；
    2. 写一半中断不会留下损坏的 parquet（旧文件保持完整，直到替换完成）。
    """
    path = _path(symbol, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for col in BAR_COLUMNS:
        if col not in out.columns:
            out[col] = None
    out = out[BAR_COLUMNS]
    out["contract"] = _normalize_label_column(out["contract"])
    out["series"] = _normalize_label_column(out["series"])
    # CTP-B：source 值受控（ctp|tq|tdx|legacy），拒绝外部脚本写任意来源
    invalid = (
        {str(value).strip().lower() for value in out["source"].dropna().unique()} - BAR_SOURCES - {BAR_SOURCE_LEGACY}
    )
    if invalid:
        raise ValueError(f"非法 bar source={sorted(invalid)}，只允许 {sorted(BAR_SOURCES)}")
    # 与 append_bars 共用 per-file flock：任何写完整个文件的调用都不能与
    # 实时追加交错（否则后写者会覆盖对方刚写入的行）。
    with _file_lock(path):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            out.to_parquet(tmp, index=False)
            os.replace(tmp, path)
        finally:
            if tmp.exists():  # 写入失败时清理临时文件
                tmp.unlink(missing_ok=True)
    return path


def load_bars_df(symbol: str, interval: str) -> pd.DataFrame | None:
    path = _path(symbol, interval)
    if not path.exists():
        return None
    return pd.read_parquet(path)


def load_bars_range(symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
    """读取 [start, end) 内的 bar（下推 row group 过滤，不整份反序列化 1m）。

    启动 seed / 当日聚合只需要最近一个交易日的 1m；1m 主历史可达数百万行，
    整份 ``load_bars_df`` 会把 tq_stream 启动拖到分钟级。ts 为北京 naive
    时间，文件按 ts 升序写入，filters 由 pyarrow 下推给 row group。
    文件缺失/损坏返回 None（调用方按无历史处理，不能拖垮启动）。
    """
    path = _path(symbol, interval)
    if not path.exists():
        return None
    try:
        frame = pd.read_parquet(
            path,
            filters=[("ts", ">=", start), ("ts", "<", end)],
        )
    except Exception as exc:  # noqa: BLE001 - 读失败按无历史，不影响启动
        logger.warning("parquet 区间读取失败 %s %s: %s", symbol, interval, str(exc)[:120])
        return None
    return frame


def list_symbols(interval: str) -> list[str]:
    directory = DATA_ROOT / "bars" / interval
    if not directory.exists():
        return []
    return sorted(p.stem for p in directory.glob("*.parquet"))


def _str_or_empty(value: object) -> str:
    """pandas 标量 → str；None/NaN → 空串。

    历史派生文件（5m/15m/60m）的 symbol/interval 列可能是 NaN——不能把
    `str(nan)` 当成品种/合约，否则回测会拿 "nan" 去撮合。
    """
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value)


def _interval_to_minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def df_to_bars(
    df: pd.DataFrame,
    *,
    symbol: str | None = None,
    interval_minutes: int | None = None,
    include_provisional: bool = True,
) -> list[Bar]:
    """DataFrame → domain Bar 列表（按 ts 升序）。

    symbol/interval 优先用调用方显式传入的值：部分历史派生文件这两列是
    NaN（早期 resample 落盘缺陷），按文件名/周期覆盖比读 NaN 可靠。
    ``series`` 是 Parquet 双字段之一，但 ``Bar`` 领域模型没有该字段（保持
    领域层不变），因此这里只读取 contract，忽略 series；旧文件缺 series 也
    不影响读取。

    tick 末根：``source=tick`` 的磁盘行是 session 末根的 provisional 终态，
    读端映射为 ``final=True, provisional=True``（不落盘 partial/forming）。
    ``include_provisional=False`` 时直接剔除这些行，供策略/回测历史入口使用。
    """
    bars: list[Bar] = []
    for row in df.sort_values("ts").itertuples(index=False):
        bar_symbol = symbol or _str_or_empty(getattr(row, "symbol", None))
        if not bar_symbol:
            raise ValueError("bar symbol 为空（文件缺少 symbol 且未显式传入）")
        source = normalize_bar_source(getattr(row, "source", None))
        provisional = source == BAR_SOURCE_TICK
        if provisional and not include_provisional:
            continue
        minutes = interval_minutes or int(row.interval_minutes)
        bars.append(
            Bar(
                symbol=bar_symbol,
                interval_minutes=minutes,
                ts=pd.Timestamp(row.ts).to_pydatetime(),
                contract=_str_or_empty(getattr(row, "contract", None)),
                open=Price(_dec(row.open)),
                high=Price(_dec(row.high)),
                low=Price(_dec(row.low)),
                close=Price(_dec(row.close)),
                volume=Quantity(_dec(row.volume)),
                open_interest=Quantity(_dec(row.open_interest)),
                final=True,
                provisional=provisional,
            )
        )
    return bars


def _dec(value: object) -> Decimal:
    """pandas 标量 → Decimal（None/NaN → 0）。"""
    if value is None:
        return ZERO
    try:
        if pd.isna(value):
            return ZERO
    except (TypeError, ValueError):
        pass
    return Decimal(str(value))


def load_bars(
    symbol: str,
    interval: str,
    *,
    include_provisional: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[Bar] | None:
    """便捷入口：直接读成 domain Bar 列表。

    默认剔除 ``source=tick`` 的 provisional 末根：策略、回测、扫描与启动
    历史入口不得把暂定 OHLCV 当真。REST/诊断需要展示时显式传入
    ``include_provisional=True``。

    可选 ``start``/``end``（[start, end)）走 parquet 过滤下推；回测只读任务
    区间，避免为 1m 全历史反序列化造成 2GB 沙箱内存溢出。
    """
    if start is not None or end is not None:
        lower = start if start is not None else datetime(1970, 1, 1)
        upper = end if end is not None else datetime.now() + timedelta(days=2)
        df = load_bars_range(symbol, interval, lower, upper)
    else:
        df = load_bars_df(symbol, interval)
    if df is None:
        return None
    return df_to_bars(
        df,
        symbol=symbol,
        interval_minutes=_interval_to_minutes(interval),
        include_provisional=include_provisional,
    )


def bar_source_at(symbol: str, interval: str, ts: datetime) -> str | None:
    """读取指定 ts 的 bar 来源；该 ts 不存在返回 None。

    末根补拉 CLI 用它判断目标 ts 是否已有定稿行（非 ``tick`` 即完成）。
    只下推读目标分钟，不整份反序列化 1m 历史。
    """
    frame = load_bars_range(symbol, interval, ts, ts + timedelta(minutes=1))
    if frame is None or frame.empty or "ts" not in frame.columns:
        return None
    stamps = pd.to_datetime(frame["ts"])
    rows = frame.loc[stamps == pd.Timestamp(ts)]
    if rows.empty:
        return None
    last = rows.iloc[-1]
    source = last["source"] if "source" in rows.columns else None
    return normalize_bar_source(source)


def latest_ts(symbol: str, interval: str) -> datetime | None:
    """读取某 (symbol, interval) 的最后一根 bar 时间（启动水位恢复用）。

    tq_stream 重启后据此初始化 last_closed_ts，补写停机/暂停期间的
    缺口。只读**最后一个 row group** 的 ts 列（1m 主历史可达数百万行，整列
    反序列化会把 tq_stream 启动拖到分钟级、且期间无法 wait_update 保活）；
    文件按 ts 升序写入，最后一组即最新。文件缺失/损坏/空表返回 None
    （调用方按“无历史”处理，不阻塞启动）。
    """
    path = _path(symbol, interval)
    if not path.exists():
        return None
    try:
        import pyarrow.parquet as pq

        parquet = pq.ParquetFile(path)
        metadata = parquet.metadata
        if metadata is None or metadata.num_row_groups == 0:
            return None
        table = parquet.read_row_group(metadata.num_row_groups - 1, columns=["ts"])
        values = table.column("ts").to_pylist()
    except Exception:  # noqa: BLE001 - 文件损坏按无历史处理，不能让启动失败
        return None
    if not values:
        return None
    ts = pd.to_datetime(pd.Series(values)).max()
    if pd.isna(ts):
        return None
    return cast(datetime, ts.to_pydatetime())


def bars_to_df(bars: list[Bar], *, source: str | None = None) -> pd.DataFrame:
    """domain Bar 列表 → DataFrame（与磁盘格式一致）。

    ``source`` 只作用于本次新增行（ctp/tq/tdx/tick）；None 表示不携带来源
    （启动 seed 等混合来源场景），落盘后该行按 legacy 读。

    ``Bar`` 领域模型没有 series 字段，这里按 ``bar.contract`` 写入 series：
    新产生的 bar 没有独立序列来源信息时，身份即其价格来源序列。直接调用
    ``save_bars`` 的 DataFrame 若缺 series 列则保持空（不伪造）。
    """
    frame = pd.DataFrame(
        [
            {
                "symbol": bar.symbol,
                "interval_minutes": bar.interval_minutes,
                "ts": bar.ts,
                "series": bar.contract,
                "contract": bar.contract,
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
                "open_interest": float(bar.open_interest),
            }
            for bar in bars
        ]
    )
    if source is not None:
        frame["source"] = source
    if "series" in frame.columns:
        frame["series"] = _normalize_label_column(frame["series"])
    if "contract" in frame.columns:
        frame["contract"] = _normalize_label_column(frame["contract"])
    return frame


def _required_decimal(payload: dict[str, object], field: str) -> Decimal:
    """payload 必填数值字段 → Decimal；缺失/NaN 抛 ValueError（fail-closed）。

    CTP-B：OHLCV 缺失不得用 ``ZERO`` 冒充 0 落盘/发布——上游字段不全时
    必须拒绝该 bar，而不是生成一根价格为 0 的假 K 线。
    """
    if field not in payload or payload[field] is None:
        raise ValueError(f"payload 缺少必填字段 {field}")
    value = payload[field]
    try:
        if pd.isna(value):
            raise ValueError(f"payload 字段 {field} 为 NaN")
    except (TypeError, ValueError):
        raise ValueError(f"payload 字段 {field} 非法") from None
    return _dec(value)


def payload_to_bar(payload: dict[str, object]) -> Bar | None:
    """总线 bar payload（dict）→ domain Bar。

    字段缺失/非法、或 OHLCV 任一缺失/NaN 时返回 None（fail-closed）：
    不得把缺失 OHLCV 当 0 写入 Parquet 或进入 canonical 仲裁。
    """
    try:
        from datetime import datetime

        return Bar(
            symbol=str(payload["symbol"]),
            interval_minutes=int(str(payload["interval_minutes"])),
            ts=datetime.fromisoformat(str(payload["ts"])),
            open=Price(_required_decimal(payload, "open")),
            high=Price(_required_decimal(payload, "high")),
            low=Price(_required_decimal(payload, "low")),
            close=Price(_required_decimal(payload, "close")),
            volume=Quantity(_required_decimal(payload, "volume")),
            open_interest=Quantity(_dec(payload.get("open_interest"))),
        )
    except (KeyError, ArithmeticError, TypeError, ValueError):
        return None


def append_bars(
    new_bars: list[Bar],
    symbol: str,
    interval: str,
    *,
    skip_existing: bool = False,
    source: str | None = None,
    overwrite_sources: Collection[str] = (),
    on_skipped: Callable[[list[datetime]], None] | None = None,
    on_overwrote: Callable[[list[datetime]], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> int:
    """增量追加（按 ts 去重，保留后到值）——实时 bar 落盘。

    ``skip_existing=True`` 时磁盘上已存在的 ts 一律保留（不覆盖），只写
    新 ts：实时通道重放的历史 1m/聚合桶不得覆盖 backfill/build 已写的
    官方 K；同一批 ``new_bars`` 内同 ts 仍取后值（TQ 定稿覆盖 tick 末根）。

    ``overwrite_sources`` 是 ``skip_existing`` 的**唯一例外**：已存在行只有
    source 在该集合内时，才允许本次同 ts 行覆盖。当前来源优先级
    ``ctp > tq > tdx > legacy``：TQ 定稿用 ``BAR_TQ_OVERWRITE={tick,tdx,legacy}``
    覆盖同 ts 的旧来源（不覆盖 ctp）；CTP 定稿可覆盖 tick；tick 自身写入必须
    保持空集合，不得覆盖任何已有行。覆盖时 ``on_overwrote`` 回调被覆盖的 ts，
    供上层写 derived_dirty。

    ``source``（CTP-B）只写入本次新增行（``ctp|tq|tdx|tick``）；非法值直接
    抛 ``ValueError``（编程错误，不静默混源）。已存在行与旧文件缺失列
    保持原样，读端按 ``legacy`` 处理。``on_skipped`` 在 skip_existing
    丢弃同 ts 时回调被跳过的时间戳，供上层发 ``BAR_PERSIST_SKIPPED_EXISTING``。
    ``on_error`` 在落盘异常时回调错误文本；行情主循环据此发
    ``md.bar.persist_failed``（不静默）。

    返回新增根数（覆盖不算新增）。本函数与 ``save_bars`` 共用 per-file
    ``flock``（独立 ``.lock`` 文件），读-合并-原子替换全程串行：tq_stream
    实时写入与末根补拉 CLI 受控补末根可并发调用而不丢行。写坏不抛，
    只 ``logger.error`` + ``on_error`` 后返回 0——积累是增强功能，
    不能拖垮调用方进程。
    """
    if not new_bars:
        return 0
    if source is not None and source not in BAR_SOURCES:
        raise ValueError(f"非法 bar source={source!r}，只允许 {sorted(BAR_SOURCES)}")
    overwrite = set(overwrite_sources)
    invalid_overwrite = overwrite - BAR_OVERWRITE_ALLOWED
    if invalid_overwrite:
        raise ValueError(f"非法 overwrite_sources={sorted(invalid_overwrite)}，只允许 {sorted(BAR_OVERWRITE_ALLOWED)}")
    try:
        fresh = bars_to_df(new_bars, source=source)
        path = _path(symbol, interval)
        # per-file flock 覆盖读-合并-原子替换全程：末根补拉 CLI 与 tq_stream
        # 并发写同一 1m 文件时，不能各自读到旧快照再互相覆盖（INV-CF-05）。
        with _file_lock(path):
            if path.exists():
                existing = pd.read_parquet(path)
                if "ts" in existing.columns:
                    # 读-改-写必须先把 ts 归一为 datetime：独立修复脚本若把 ts
                    # 写成字符串（Q-15），后续与 fresh datetime concat 会混合
                    # Timestamp/str，sort_values 抛 TypeError 导致整段实时落盘失败。
                    existing["ts"] = pd.to_datetime(existing["ts"])
                if skip_existing and "ts" in existing.columns:
                    # parquet 的 ts dtype 可能是 us/ns，统一转换后比较
                    existing_ts = pd.to_datetime(existing["ts"])
                    fresh_ts = pd.to_datetime(fresh["ts"])
                    duplicates = fresh_ts.isin(existing_ts)
                    overwritten = pd.Series(False, index=fresh.index).to_numpy()
                    if duplicates.any() and overwrite:
                        existing_frame = pd.DataFrame(
                            {
                                "ts": existing_ts.to_numpy(),
                                "_source": (
                                    existing["source"].map(normalize_bar_source)
                                    if "source" in existing.columns
                                    else pd.Series(
                                        [BAR_SOURCE_LEGACY] * len(existing),
                                        index=existing.index,
                                        dtype="object",
                                    )
                                ).to_numpy(),
                            }
                        )
                        source_by_ts = existing_frame.drop_duplicates("ts", keep="last").set_index("ts")["_source"]
                        overwritten = duplicates.to_numpy() & fresh_ts.map(source_by_ts).isin(overwrite).to_numpy()
                    skipped = duplicates.to_numpy() & ~overwritten
                    if skipped.any() and on_skipped is not None:
                        on_skipped([stamp.to_pydatetime() for stamp in fresh_ts[skipped]])
                    if overwritten.any() and on_overwrote is not None:
                        on_overwrote([stamp.to_pydatetime() for stamp in fresh_ts[overwritten]])
                    fresh = fresh[~skipped]
                    if fresh.empty:
                        return 0
                combined = pd.concat([existing, fresh], ignore_index=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                combined = fresh
            before = len(combined)
            combined = combined.drop_duplicates(subset=["ts"], keep="last").sort_values("ts")
            added = len(combined) - (before - len(fresh))
            # 原子写（与 save_bars 同款）：tq_stream 写入中途进程被杀会留下截断的
            # parquet（2026-10-30 hc 1m "magic bytes not found" 实证），build_intervals
            # /API 读取方随机踩雷——必须 tmp + os.replace
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            try:
                combined.to_parquet(tmp, index=False)
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
        return max(added, 0)
    except Exception as exc:  # noqa: BLE001 - 落盘失败记日志并按未新增返回，不拖垮行情调用方
        # 只记录品种/周期与截断后的异常文本，不打印 bar 内容（避免日志膨胀；
        # 调用方按返回 0 视为本次未新增）
        message = str(exc)[:120]
        logger.error("parquet 增量落盘失败 %s %s: %s", symbol, interval, message)
        if on_error is not None:
            try:
                on_error(message)
            except Exception:  # noqa: BLE001 - 事件回调失败不得再抛
                logger.warning("parquet 落盘失败回调异常 %s %s", symbol, interval)
        return 0


_AGG = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
    "open_interest": "last",
}


def resample_bars(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """分钟 OHLCV 重采样（按墙钟时间，label/closed 取左边界）。

    期货夜盘跨零点按墙钟自然分段（21:00-23:59 与 00:00-02:30 各属各段），
    与通用行情软件横轴一致。日线不做重采样（走 day 文件）。
    """
    if minutes <= 1:
        return df.sort_values("ts").reset_index(drop=True)
    if df.empty:
        return df
    work = df.copy()
    work["ts"] = pd.to_datetime(work["ts"])
    work = work.set_index("ts").sort_index()
    grouped = work.resample(f"{minutes}min", label="left", closed="left").agg(_AGG)
    grouped = grouped.dropna(subset=["open", "close"]).reset_index()
    for column in ("symbol", "interval_minutes", "contract"):
        if column in work.columns:
            grouped[column] = work[column].iloc[0]
    grouped["interval_minutes"] = minutes
    columns = [
        "symbol",
        "interval_minutes",
        "ts",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "open_interest",
        "contract",
    ]
    return grouped[[c for c in columns if c in grouped.columns]]
