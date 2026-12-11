#!/usr/bin/env python3

"""TQSDK 主力连续行情导入（真主力，非拼接近似）。



与新浪（fetch_history.py）的分工：

- TQSDK：`KQ.m@{EX}.{symbol}` 主力连续，**真主力**（数据源内部完成换约），

  但每序列仅最近 10000 根——小周期覆盖有限（5m 约 7 个月、1m 约 1.5 个月，

  15m 约 1.8 年、日线约 40 年）。

- 新浪：多合约拼接，覆盖约 2 年但有交接期空档（已过滤僵尸数据）。



因此默认 **merge（合并）**：TQSDK 覆盖同 ts 的那段（真主力优先），更早的

保留新浪历史——既有长历史，近期又是真主力。需要"纯 TQSDK"时用 --replace。



用法（容器内）：

    export TQ_USER=xxx TQ_PASS=yyy

    python scripts/data/fetch_tq.py --symbols rb,hc --intervals 5m

    python scripts/data/fetch_tq.py --symbols rb --intervals 5m,15m,day --replace

"""



from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))



import pandas as pd

from futures_trading.common.instrument_registry import get_instrument, known_symbols
from futures_trading.trading.infrastructure.market_data.parquet_store import load_bars_df, save_bars

# 周期 → (秒数, interval 目录名)

def _ensure_series_column(df: pd.DataFrame) -> pd.DataFrame:
    """写盘前保证 series 列存在（旧文件合并后可能缺列）。

    TQ 拉取行在 ``fetch_one`` 已写入 series=contract；这里只兜底整列存在，
    不对既有新浪等其它来源的空 series 伪造值。
    """
    if "series" not in df.columns:
        df["series"] = df["contract"] if "contract" in df.columns else None
    return df


def _alarm_handler(_signum, _frame):
    """单序列拉取超时（TQSDK 对异常品种会死等——强制中断跳过）。"""
    raise TimeoutError("kline fetch timeout")


INTERVALS = {

    "1m": 60,

    "3m": 180,

    "5m": 300,

    "15m": 900,

    "30m": 1800,

    "60m": 3600,

    "4h": 14400,

    "day": 86400,

}

MAX_BARS = 10000  # TQSDK 每序列上限





def _load_env() -> tuple[str, str]:

    """账号密码：环境变量 → .devcontainer/.env 明文 → .env 密文（TQ_*_ENC）。"""

    user = os.getenv("TQ_USER", "")

    pwd = os.getenv("TQ_PASS", "")

    if user and pwd:

        return user, pwd

    env_file = Path(__file__).resolve().parents[3] / ".devcontainer" / ".env"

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

        except Exception:  # noqa: BLE001 - 凭证解密失败按未配置返回空，脚本提示缺凭据

            return "", ""

    return "", ""





def _continuous_symbol(symbol: str) -> str:

    """品种 → TQSDK 主力连续代码（KQ.m@{交易所}.{品种}）。"""

    inst = get_instrument(symbol)

    return f"KQ.m@{inst.exchange.value}.{symbol}"





def fetch_one(
    api, symbol: str, interval: str, max_bars: int = MAX_BARS, only_today: bool = False
) -> pd.DataFrame | None:

    """取单个品种单个周期的主力连续序列（最多 max_bars 根，only_today=True 时仅保留最新交易日）。"""

    tq_symbol = _continuous_symbol(symbol)

    try:

        klines = api.get_kline_serial(tq_symbol, INTERVALS[interval], data_length=max_bars)

    except Exception as exc:  # noqa: BLE001 - 该品种/周期不可用时返回 None，由主循环跳过

        print(f"  [跳过] {symbol} {interval}: {str(exc)[:80]}")

        return None

    # TQSDK 3.x 的 get_kline_serial 同步返回（阻塞至数据到达），无需等待循环

    df = klines.copy()

    df = df[df["close"].notna()]

    if df.empty:

        return None

    out = pd.DataFrame(

        {

            "symbol": symbol,

            "interval_minutes": INTERVALS[interval] // 60 if interval != "day" else 1440,

            "ts": pd.to_datetime(df["datetime"], unit="ns", utc=True).dt.tz_convert(

                "Asia/Shanghai"

            ).dt.tz_localize(None),

            "open": df["open"].astype(float),

            "high": df["high"].astype(float),

            "low": df["low"].astype(float),

            "close": df["close"].astype(float),

            "volume": df["volume"].astype(float),

            "open_interest": df["close_oi"].astype(float) if "close_oi" in df.columns else 0.0,

            "contract": tq_symbol,  # 主力连续（数据源已完成换约，回测不再移仓）

            # series = 实际价格来源序列；TQ 当前就是 KQ.m 主力连续标签，
            # 与 contract 同值（TQ 导入不伪造具体合约）。
            "series": tq_symbol,

        }

    )

    out = out.sort_values("ts").reset_index(drop=True)

    # only_today: 仅保留最新交易日的数据
    if only_today and not out.empty:
        out["ts"] = pd.to_datetime(out["ts"])
        latest_day = out["ts"].dt.date.max()
        out = out[out["ts"].dt.date == latest_day].reset_index(drop=True)

    return out





def main() -> int:

    parser = argparse.ArgumentParser(description="TQSDK 主力连续行情导入")

    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部）")

    parser.add_argument("--intervals", default="1m,day", help="逗号分隔周期（默认 1m,day）")

    parser.add_argument("--replace", action="store_true", help="纯 TQSDK 覆盖（默认与现有数据合并）")

    parser.add_argument(
        "--max-bars",
        type=int,
        default=MAX_BARS,
        help=f"每序列拉取根数上限（默认 {MAX_BARS}，增量建议 300~500）",
    )

    parser.add_argument(
        "--only-today",
        action="store_true",
        help="仅拉取最新交易日的 1m+day（增量模式，配合 --max-bars 使用）",
    )

    args = parser.parse_args()



    user, pwd = _load_env()

    if not user or not pwd:

        print("[错误] 缺少 TQSDK 账号：请设置 TQ_USER/TQ_PASS 环境变量或写入 backend/.env（已 gitignore）")

        return 2



    try:

        from tqsdk import TqApi, TqAuth

    except ImportError:

        print("[错误] 未安装 tqsdk：pip install tqsdk")

        return 2



    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()

    intervals = [i for i in args.intervals.split(",") if i in INTERVALS]

    if not intervals:

        print(f"[错误] 周期无效，可选：{','.join(INTERVALS)}")

        return 2



    # TqApi 建连/登录（wss 握手 + 认证）同样可能无限等待——60s 硬超时
    signal.signal(signal.SIGALRM, _alarm_handler)
    signal.alarm(60)
    try:
        api = TqApi(auth=TqAuth(user, pwd))
    finally:
        signal.alarm(0)

    ok = 0

    skipped: list[tuple[str, str]] = []  # 超时/失败收集（免费源限流，结束后重试一轮）

    try:
        consec_timeouts = 0
        breaker = False
        for symbol in symbols:
            for interval in intervals:
                # 每序列 45s 硬超时：TQSDK 同步 API 对异常品种会死等（实测
                # 曾卡死 3 小时），alarm 强制中断跳过
                signal.signal(signal.SIGALRM, _alarm_handler)
                signal.alarm(45)
                try:
                    df = fetch_one(api, symbol, interval, max_bars=args.max_bars, only_today=args.only_today)
                finally:
                    signal.alarm(0)
                if df is None:
                    skipped.append((symbol, interval))
                    consec_timeouts += 1
                    # 熔断：免费源会话限流后，后续序列会**全部**死等（实测级联
                    # 45s×N 耗尽 3600s 预算）——连续 4 个超时即中止主循环，交由重试轮
                    if consec_timeouts >= 4:
                        print(
                            f"[熔断] 连续 {consec_timeouts} 个序列超时——免费源会话疑似被限流，"
                            f"跳过剩余序列（{symbol} 之后），交由重试轮",
                            flush=True,
                        )
                        breaker = True
                        break
                    continue
                consec_timeouts = 0
                tq_start = df["ts"].min()
                if not args.replace:
                    old = load_bars_df(symbol, interval)
                    if old is not None and not old.empty:
                        old["ts"] = pd.to_datetime(old["ts"])
                        df = (
                            pd.concat([old, df], ignore_index=True)
                            .drop_duplicates(subset=["ts"], keep="last")  # TQSDK 真主力优先
                            .sort_values("ts")
                            .reset_index(drop=True)
                        )
                        # 统一 contract：TQSDK 覆盖区间内一律标记为主力连续。
                        # 否则两源在休市/稀疏时段的 bar 交错（contract 反复切换）
                        # 会被回测误判为频繁换约而触发无谓移仓。
                        df.loc[df["ts"] >= tq_start, "contract"] = _continuous_symbol(symbol)
                        df.loc[df["ts"] >= tq_start, "series"] = _continuous_symbol(symbol)
                _ensure_series_column(df)
                save_bars(df, symbol, interval)
                mode = "覆盖" if args.replace else "合并"
                print(
                    f"  [进度 {ok + 1}/{len(symbols) * len(intervals)}] {symbol} {interval}"
                    f" {len(df)} 根（{mode}）",
                    flush=True,
                )
                ok += 1
            if breaker:
                break

        # 重试一轮（限流超时的序列，间隔后通常恢复）。⚠️ 必须同样 45s 硬超时——
        # 2026-10-27 事故：重试轮无 alarm，被限流会话死等至整个任务被 3600s 杀掉
        if skipped:
            print(f"[重试] {len(skipped)} 个超时组合，重新拉取…", flush=True)
            time.sleep(10)
            for symbol, interval in skipped:
                signal.signal(signal.SIGALRM, _alarm_handler)
                signal.alarm(45)
                try:
                    df = fetch_one(api, symbol, interval, max_bars=args.max_bars, only_today=args.only_today)
                except Exception as exc:  # noqa: BLE001 - 会话仍被限流时记录并跳过多品种抓取
                    print(f"  [仍失败] {symbol} {interval}: {str(exc)[:60]}", flush=True)
                    continue
                finally:
                    signal.alarm(0)
                if df is None:
                    print(f"  [仍失败] {symbol} {interval}", flush=True)
                    continue
                tq_start = df["ts"].min()
                if not args.replace:
                    old_df = load_bars_df(symbol, interval)
                    if old_df is not None and not old_df.empty:
                        old_df["ts"] = pd.to_datetime(old_df["ts"])
                        df = (
                            pd.concat([old_df, df], ignore_index=True)
                            .drop_duplicates(subset=["ts"], keep="last")
                            .sort_values("ts")
                            .reset_index(drop=True)
                        )
                        df.loc[df["ts"] >= tq_start, "contract"] = _continuous_symbol(symbol)
                        df.loc[df["ts"] >= tq_start, "series"] = _continuous_symbol(symbol)
                _ensure_series_column(df)
                save_bars(df, symbol, interval)
                ok += 1
                print(f"  [重试成功] {symbol} {interval} {len(df)} 根", flush=True)
    finally:

        api.close()

    print(f"[完成] 共写入 {ok} 个品种/周期组合")

    return 0





if __name__ == "__main__":

    sys.exit(main())

