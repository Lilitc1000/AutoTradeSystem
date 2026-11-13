"""tq_stream：TQSDK 真实行情源 → Redis 总线（与 CTP/SimNow 输出完全一致）。

用途：替代 SimNow 的**行情**角色（仿真价与真实市场有偏离），交易仍走
SimNow/实盘（trade_gateway）。天勤账号本身就是行情源（免费），无需交易账户。

  md.tick.{symbol}   实时 tick（五档/OHLC/昨收，与 CTP payload 约定一致）
  md.bar.{symbol}    K 线（多周期序列；payload 必带 final，true=定稿 false=forming）
  md:last:{symbol}   行情快照（TTL 600s，REST/前端读取）

重要实现说明：
- **TQSDK 3.x 的同步 API（get_quote_list/get_kline_serial/wait_update）不能
  在 asyncio 协程里调用**——内部跨事件循环桥接会 KeyError/RuntimeError。
  故本进程主体是**同步**风格：TqApi 同步循环 + 同步 Redis 客户端。
- get_quote_list 一次批量（逐个 get_quote 会每个等满 deadline）；
  kline 序列同步逐个订阅（10000 根历史一次性拉取，每个约 3-7 秒，
  全品种启动需要数分钟，之后常驻）。

用法（容器内）：
    TQ_USER=xxx TQ_PASS=yyy python3 processes/tq_stream.py --symbols rb,hc,i
    --symbols 缺省取全部注册品种；--intervals 1m,5m
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.instrument_registry import get_instrument, known_symbols  # noqa: E402
from futures_trading.common.types import Price, Quantity  # noqa: E402
from futures_trading.trading.application.dtos import Bar  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import append_bars  # noqa: E402

logger = logging.getLogger("tq_stream")


class _AlarmBreak(Exception):
    """alarm 中断 wait_update（非错误——用于定期检查控制信号）。"""


def _alarm_break(_signum, _frame):
    raise _AlarmBreak()

# 周期 → 秒数
INTERVAL_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600}


def _opt(value: Any) -> str | None:
    if value is None or value != value:  # None / NaN
        return None
    return str(value)


def _quote_payload(quote: Any, symbol: str) -> dict[str, Any]:
    """TQSDK quote → tick payload（与 CTP 的 tick_to_payload 约定一致）。

    前端消费约定：last/bid1/ask1/pre_close/open/high/low/avg 为标量字符串；
    bids/asks 为 [[price, volume], ...] 买一→买五 / 卖一→卖五。

    F-71：TQSDK ``Quote`` 的当日最高/最低/均价字段名是
    ``highest`` / ``lowest`` / ``average``（tqsdk 3.10.3 `objs.Quote` 不存在
    ``high`` / ``low`` / ``avg_price``，取错会全部得到 None → md:last 的快照
    high/low/avg 恒为 null）。对外 payload 键名保持 CTP 契约的 high/low/avg，
    消费侧（前端 QuoteSnapshot、trade_gateway._tick_from_snapshot）不变。
    """

    def _f(field: str) -> str | None:
        return _opt(getattr(quote, field, None))

    bids, asks = [], []
    for i in range(1, 6):
        p, v = _f(f"bid_price{i}"), _f(f"bid_volume{i}")
        if p is not None:
            bids.append([p, v or "0"])
        p, v = _f(f"ask_price{i}"), _f(f"ask_volume{i}")
        if p is not None:
            asks.append([p, v or "0"])
    return {
        "symbol": symbol,
        "ts": str(getattr(quote, "datetime", "")),
        "last": _f("last_price") or "",
        "volume": _f("volume") or "0",
        "open_interest": _f("open_interest") or "0",
        "bid1": _f("bid_price1"),
        "ask1": _f("ask_price1"),
        "pre_close": _f("pre_close"),
        # 昨结算价——期货涨跌幅的法定基准（股票才用昨收）
        "pre_settlement": _f("pre_settlement"),
        "open": _f("open"),
        # F-71：TQSDK 字段名 highest/lowest/average，对外契约仍是 high/low/avg
        "high": _f("highest"),
        "low": _f("lowest"),
        "avg": _f("average"),
        "turnover": _f("amount"),
        "bids": bids,
        "asks": asks,
        # F80-A：md:last 语义收敛为 TQ-only；source 供读端/前端区分来源。
        "source": "tq",
        "depth_levels": min(len(bids), len(asks)),
        "contract": getattr(quote, "underlying_symbol", "") or symbol,
    }


def _to_beijing(value: Any):
    """TQSDK datetime（UTC 纳秒）→ 北京时间 naive datetime。

    TQSDK 的 kline datetime 列是 unix epoch 纳秒（UTC）——直接 pd.Timestamp
    得到的是 UTC 时间，必须 +8h 转北京（fetch_tq 同样处理），否则落盘的
    bar 时间会差 8 小时、排序错乱。
    """
    import pandas as pd

    return pd.Timestamp(value, tz="UTC").tz_convert("Asia/Shanghai").tz_localize(None)


def _bar_payload(
    row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool
) -> dict[str, Any]:
    """TQSDK kline row → bar payload（与 CTP 的 _bar_payload 约定一致）。

    F-82：实时 payload 必须显式携带 ``final``——消费侧对缺字段 fail-closed
    （forming 只更新缓存、不驱动策略决策）。``final`` 不用默认值，强制发布
    入口显式声明终态，避免把 forming 冒充 final。
    """
    return {
        "symbol": symbol,
        "contract": contract,
        "interval_minutes": interval_minutes,
        "ts": _to_beijing(row.get("datetime")).isoformat(),
        "open": str(row.get("open", "")),
        "high": str(row.get("high", "")),
        "low": str(row.get("low", "")),
        "close": str(row.get("close", "")),
        "volume": str(row.get("volume", "")),
        "open_interest": str(row.get("close_oi", "")),
        "final": bool(final),
    }


def _bar_from_row(
    row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool = True
) -> Bar:
    """TQSDK kline row → 落盘 Bar。

    F-88：open_interest 必须取 close_oi，与 `_bar_payload` 发布口径一致；
    否则实时落盘的 1m/5m/15m/60m OI 恒为 0。NaN/缺失按 0 处理，不写 NaN。
    F-82：``final`` 仅用于内存语义（Parquet 不落该字段）；默认 True 只服务
    历史/测试构造，实时路径必须显式传。
    """
    return Bar(
        symbol=symbol,
        interval_minutes=interval_minutes,
        ts=_to_beijing(row["datetime"]).to_pydatetime(),
        open=Price(str(row["open"])),
        high=Price(str(row["high"])),
        low=Price(str(row["low"])),
        close=Price(str(row["close"])),
        volume=Quantity(str(row["volume"])),
        open_interest=Quantity(_opt(row.get("close_oi")) or "0"),
        contract=contract,
        final=final,
    )


def _is_new_bar(seen: dict[tuple[str, str], str], key: tuple[str, str], ts: str) -> bool:
    """同一 key 的同一 ts 只处理一次（完成 bar / forming bar 各用独立字典）。"""
    if seen.get(key) == ts:
        return False
    seen[key] = ts
    return True


def _collect_persist_rows(
    kl: Any,
    *,
    force: bool,
    last_closed_ts: dict[tuple[str, str], str],
    last_forming_ts: dict[tuple[str, str], str],
    key: tuple[str, str],
    last_final_ts: dict[tuple[str, str], str] | None = None,
    now: datetime | None = None,
    minutes: int = 0,
) -> list[tuple[Any, bool]]:
    """选出本次循环需要落盘/发布的 kline 行，并标记是否为 final。

    F-89：完成 bar 与 forming bar 使用独立去重键——forming bar 写入后，
    下一根完成 bar 仍会被判定为新 ts 并落盘最终 OHLCV；若两者共用一个
    去重键，完成 bar 会被误判为已写而永久跳过。

    F-82：返回 ``(row, final)``。完成 bar 一律 final=True；forming bar
    final=False。收盘末根不会等来“下一根”触发，额外用 ``now`` 判断
    ``bar.ts + interval <= now``：已过结束时刻且该 ts 尚未发布过 final 时，
    在 30s force 周期把它作为 final 发布一次（不依赖精确 session 表）。

    pause/resume 会重建 kline 序列，但 `last_closed_ts` 保留旧水位；此处按
    水位补写所有未处理完成 bar（append_bars 按 ts 幂等），避免 pause 跨过
    多个 bar 周期后中间 bar 永久缺失。
    """
    import pandas as pd

    if last_final_ts is None:
        last_final_ts = {}
    rows: list[tuple[Any, bool]] = []
    if len(kl) < 2:
        return rows
    closed = kl.iloc[:-1]
    closed_ts = closed["datetime"]
    watermark = last_closed_ts.get(key)
    if watermark is None:
        # 首次订阅只落最后一根完成 bar，不回补整段历史
        pending = closed.tail(1)
    elif str(closed_ts.iloc[-1]) == watermark:
        pending = closed.iloc[0:0]
    else:
        # 统一成时间戳比较：兼容 tqsdk 的纳秒纪元、历史 float 水位与 datetime64
        if watermark.isdigit():
            watermark_ts = pd.Timestamp(int(watermark))
        else:
            try:
                watermark_ts = pd.Timestamp(float(watermark))
            except ValueError:
                watermark_ts = pd.Timestamp(watermark)
        pending = closed[pd.to_datetime(closed_ts) > watermark_ts]
    if not pending.empty:
        # 从列取标量，避免行 Series 跨 dtype 向上转型把纳秒纪元变成科学计数
        last_closed = str(pending["datetime"].iloc[-1])
        last_closed_ts[key] = last_closed
        last_final_ts[key] = last_closed
        # 已完成的 bar 值不再变化，全部是 final。
        rows.extend((pending.iloc[i], True) for i in range(len(pending)))
    if force:
        # 同样从列取标量，保证 forming 水位格式稳定（不受行 Series 转型影响）
        ts_last = str(kl["datetime"].iloc[-1])
        if last_final_ts.get(key) == ts_last:
            return rows
        last_row = kl.iloc[-1]
        if now is not None and _bar_is_finished(last_row, minutes, now):
            # 收盘末根/延迟完成：已过 bar 结束时刻但 tqsdk 尚未滚动出下一根，
            # 此时 OHLCV 已定稿——作为 final 发布一次（30s force 兜底）。
            last_final_ts[key] = ts_last
            rows.append((last_row, True))
        elif _is_new_bar(last_forming_ts, key, ts_last):
            rows.append((last_row, False))
    return rows


def _bar_is_finished(row: Any, minutes: int, now: datetime) -> bool:
    """bar.ts + interval 是否已到本地时间（仅用于收盘末根 final 兜底）。

    只使用 bar 自身时间与本地时钟（容器 TZ=Asia/Shanghai），不引入精确
    session 表（A1-6a）；收盘后没有下一根 bar 时，这是唯一能判定末根
    已定稿的依据。

    TODO(A1-6a)：本判据只能回答"周期时间已过"，不能区分交易所收盘、
    午休/小节休息与 tqsdk 断线；断线时停更的末根也会被标 final。精确
    session 表落地后，应改为"bar.ts+interval 是 session 结束时刻"才补发
    final，并在无法判定时保持不发布（宁可该根不决策）。
    """
    if minutes <= 0:
        return False
    closed_at = _to_beijing(row.get("datetime")).to_pydatetime() + timedelta(minutes=minutes)
    return bool(now >= closed_at)


def _tq_symbol(symbol: str) -> str:
    inst = get_instrument(symbol)
    return f"KQ.m@{inst.exchange.value}.{symbol}"


def _load_credentials() -> tuple[str, str]:
    """凭据加载：环境变量明文 → .env 明文 → .env 密文（TQ_*_ENC，Fernet 解密）。"""
    user = os.getenv("TQ_USER", "")
    pwd = os.getenv("TQ_PASS", "")
    if user and pwd:
        return user, pwd
    env_file = Path(__file__).resolve().parents[4] / ".devcontainer" / ".env"
    if not env_file.exists():
        return "", ""
    user_plain = pass_plain = user_enc = pass_enc = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_USER_ENC="):
            user_enc = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS_ENC="):
            pass_enc = line.split("=", 1)[1].strip().strip('"')
    if user_plain and pass_plain:
        return user_plain, pass_plain
    if user_enc and pass_enc:
        try:
            from futures_trading.common.crypto import decrypt

            return decrypt(user_enc), decrypt(pass_enc)
        except Exception:  # noqa: BLE001 密钥不匹配时回退空
            return "", ""
    return "", ""


def _settings():
    from futures_trading.common.settings import settings

    return settings


def run(symbols: list[str], intervals: list[str]) -> int:
    import redis
    from tqsdk import TqApi, TqAuth

    user, pwd = _load_credentials()
    if not user or not pwd:
        logger.error("缺少 TQ_USER/TQ_PASS（环境变量或 .devcontainer/.env）")
        return 2

    settings = _settings()
    r = redis.from_url(settings.redis_url, decode_responses=True)

    def channel(name: str) -> str:
        return f"{settings.redis_key_prefix}:{name}"

    def publish(name: str, payload: dict[str, Any]) -> None:
        r.publish(channel(name), json.dumps(payload, ensure_ascii=False, default=str))

    api = TqApi(auth=TqAuth(user, pwd))

    # 控制频道订阅（maintenance 的 pause/resume + trade_gateway 按需订阅）
    ps = r.pubsub()
    ps.subscribe(channel("maintenance:control"), channel("md.subscribe"))

    def _wait_resume(pubsub) -> None:
        while True:
            msg = pubsub.get_message(timeout=1.0)
            if msg is not None and msg.get("data") == "resume":
                return

    def _resubscribe() -> None:
        """重建订阅（pause 后 api 已关闭，重新订阅 quote + kline）。"""
        for symbol, q in quotes.items():
            quotes[symbol] = api.get_quote(q.instrument_id)
        for key in list(klines):
            symbol, interval = key
            klines[key] = api.get_kline_serial(_tq_symbol(symbol), INTERVAL_SECONDS[interval])
        logger.info("重新订阅完成：%d quote + %d kline", len(quotes), len(klines))

    # 阶段 1：quote 批量订阅（一次等待，数秒）
    tq_symbols = [_tq_symbol(s) for s in symbols]
    quote_list = api.get_quote_list(tq_symbols)
    quotes = dict(zip(symbols, quote_list, strict=True))
    logger.info("quote 订阅完成：%d 个品种", len(quotes))

    # 阶段 2：kline 序列逐个订阅（同步阻塞，10000 根历史一次性拉取）
    klines: dict[tuple[str, str], Any] = {}
    t0 = time.time()
    for i, symbol in enumerate(symbols):
        tq = _tq_symbol(symbol)
        for interval in intervals:
            klines[(symbol, interval)] = api.get_kline_serial(tq, INTERVAL_SECONDS[interval])
        if i % 10 == 9:
            logger.info("kline 订阅进度 %d/%d（%.0fs）", i + 1, len(symbols), time.time() - t0)
    logger.info(
        "tq_stream 就绪：%d 品种 × %d 周期（%.0fs）", len(symbols), len(intervals), time.time() - t0
    )

    last_closed_ts: dict[tuple[str, str], str] = {}
    last_forming_ts: dict[tuple[str, str], str] = {}
    last_final_ts: dict[tuple[str, str], str] = {}
    last_push = 0.0
    persist = os.getenv("ATS_PERSIST_MIN1", "1") == "1"

    def _persist_row(row: Any, symbol: str, interval: str, minutes: int, *, final: bool) -> None:
        """推送 + 落盘单根 bar（append_bars 按 ts 去重，重复写幂等）。"""
        raw_contract = getattr(quotes.get(symbol), "underlying_symbol", "") or _tq_symbol(symbol)
        # TQSDK underlying_symbol 形如 SHFE.rb2701；执行侧只认 rb2701。
        contract = raw_contract.split(".")[-1] if "." in raw_contract else raw_contract
        payload = _bar_payload(row, symbol, minutes, contract, final=final)
        publish(f"md.bar.{symbol}", payload)
        if not persist:
            return
        try:
            append_bars([_bar_from_row(row, symbol, minutes, contract, final=final)], symbol, interval)
        except Exception as exc:  # noqa: BLE001 落盘失败不影响推送
            logger.warning("bar 落盘失败 %s %s: %s", symbol, interval, str(exc)[:80])
    try:
        # 启动即推初值（is_changing 只捕捉变化——不推初值则休市时段前端无行情）
        for symbol, quote in quotes.items():
            payload = _quote_payload(quote, symbol)
            publish(f"md.tick.{symbol}", payload)
            r.set(channel(f"md:last:{symbol}"), json.dumps(payload, ensure_ascii=False, default=str), ex=600)
        last_push = time.time()

        while True:
            # 控制信号：maintenance 批量拉取前发 pause（本进程主动断开 TQSDK
            # 连接释放速率配额），拉完发 resume（重建订阅继续实时推送）
            ctrl = ps.get_message(timeout=0.05)
            if ctrl is not None:
                raw_ctrl = ctrl.get("data")
                if raw_ctrl == "pause":
                    logger.info("收到 pause——断开 TQSDK 释放配额（等待 resume）")
                    api.close()
                    _wait_resume(ps)
                    logger.info("收到 resume——重建订阅恢复实时推送")
                    api = TqApi(auth=TqAuth(user, pwd))
                    _resubscribe()
                    last_push = 0.0
                    continue
                elif raw_ctrl == "resume":
                    logger.info("收到 resume（未暂停状态，忽略）")
                elif isinstance(raw_ctrl, str) and raw_ctrl.startswith("{"):
                    try:
                        request = json.loads(raw_ctrl)
                        wanted = [str(s) for s in request.get("symbols", []) if str(s)]
                        requested_intervals = [
                            str(i) for i in request.get("intervals", intervals) if str(i) in INTERVAL_SECONDS
                        ] or intervals
                        added = 0
                        for symbol in wanted:
                            if symbol in quotes:
                                continue
                            try:
                                quotes[symbol] = api.get_quote(_tq_symbol(symbol))
                            except Exception as exc:  # noqa: BLE001
                                logger.warning("按需订阅 quote 失败 %s: %s", symbol, str(exc)[:80])
                                continue
                            for interval in requested_intervals:
                                klines.setdefault(
                                    (symbol, interval),
                                    api.get_kline_serial(_tq_symbol(symbol), INTERVAL_SECONDS[interval]),
                                )
                            added += 1
                        if added:
                            logger.info("按需订阅完成：%s（%d 个品种）", ",".join(wanted), added)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("md.subscribe 解析失败: %s", str(exc)[:100])

            # wait_update 无超时参数，周末无行情时会永久阻塞——用 alarm 每
            # 5 秒中断一次，保证控制信号（pause/resume）能被及时处理
            signal.signal(signal.SIGALRM, _alarm_break)
            signal.alarm(5)
            try:
                api.wait_update()
            except _AlarmBreak:
                pass
            finally:
                signal.alarm(0)
            now = time.time()
            force = now - last_push >= 30
            # 1) 行情快照 → md.tick + 快照键（变化即推 + 30s 兜底）
            for symbol, quote in quotes.items():
                if api.is_changing(quote) or force:
                    payload = _quote_payload(quote, symbol)
                    publish(f"md.tick.{symbol}", payload)
                    r.set(
                        channel(f"md:last:{symbol}"),
                        json.dumps(payload, ensure_ascii=False, default=str),
                        ex=600,
                    )
                    last_push = now
            # 2) 新 bar 检测 + 落盘。
            # 注意：is_changing(kl, "datetime") 对 K 线序列的 datetime 列**不触发**
            # （实测 5 分钟 0 次——datetime 列的变化不被 field 级检测捕获），
            # 故按 last_closed_ts 水位判断完成 bar，形成独立于 is_changing 的补写路径。
            for (symbol, interval), kl in klines.items():
                if len(kl) < 2:
                    continue
                minutes = INTERVAL_SECONDS[interval] // 60
                # a) 新 bar 出现 → 落盘上一根（此时它已定稿，值不再变）
                # b) 兜底：周期性 upsert **当前最后一根**——收盘最后一根
                #    （如夜盘 22:59、日盘 14:59）永远不会等来"下一根"触发，
                #    历史上一整天都缺末根；写入进行中的 bar 也让分时图实时推进
                rows = _collect_persist_rows(
                    kl,
                    force=force,
                    last_closed_ts=last_closed_ts,
                    last_forming_ts=last_forming_ts,
                    key=(symbol, interval),
                    last_final_ts=last_final_ts,
                    now=datetime.now(),
                    minutes=minutes,
                )
                for row, final in rows:
                    _persist_row(row, symbol, interval, minutes, final=final)
    except KeyboardInterrupt:
        logger.info("tq_stream 收到退出信号")
    finally:
        api.close()
        r.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TQSDK 真实行情 → Redis 总线")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument("--intervals", default="1m,5m", help="K 线周期")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [tq_stream] %(message)s")
    known = sorted(known_symbols())
    # 大小写不敏感匹配：注册表的品种有大小写之分（rb 小写、TA 大写），
    # 配置里写错大小写会被静默跳过（实测 33 个只订阅到 16 个）
    by_lower = {s.lower(): s for s in known}
    wanted = []
    skipped = []
    for raw in args.symbols.split(","):
        s = raw.strip()
        if not s:
            continue
        hit = s if s in by_lower.values() else by_lower.get(s.lower())
        (wanted if hit else skipped).append(hit or s)
    symbols = wanted or known
    if skipped:
        logger.warning("跳过未注册品种（大小写/目录不符）：%s", ",".join(skipped))
    intervals = [i for i in args.intervals.split(",") if i in INTERVAL_SECONDS]
    return run(symbols, intervals)


if __name__ == "__main__":
    sys.exit(main())
