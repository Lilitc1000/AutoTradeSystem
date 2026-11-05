#!/usr/bin/env python3
"""分批拉取 TQSDK 数据（应对免费源限流——单批 40 个品种，批间休息）。"""

import contextlib
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import known_symbols  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_tq  # noqa: E402

BATCH = int(sys.argv[1]) if len(sys.argv) > 1 else 40
REST = 120
# 周期优先级（细周期优先——限流砍后段时 1m/3m 已拿到；day 放最后，
# 因为 day 一天只有 1 根、丢失影响最小，且窗口最长最容易补）
IV_ORDER = sys.argv[2] if len(sys.argv) > 2 else "1m,day"  # 默认仅 1m+day（重构后其余周期本地聚合）

def _majority_first(symbols: list[str]) -> list[str]:
    """按 day 最近 5 日**持仓量均值**降序——取代手写清单（客观依据）。

    持仓量代表市场规模/深度，每日数据自动反映市场变化（不再漏掉 lc/p/c 等
    实际活跃品种）；无 day 数据的品种排最后。
    """
    root = Path(__file__).resolve().parents[1] / "data" / "bars" / "day"
    scored: list[tuple[str, float]] = []
    for s in symbols:
        oi = 0.0
        p = root / f"{s}.parquet"
        if p.exists():
            try:
                df = pd.read_parquet(p)
                if not df.empty and "open_interest" in df.columns:
                    recent = df.sort_values("ts").tail(5)
                    oi = float(recent["open_interest"].mean() or 0)
            except Exception:  # noqa: BLE001 读失败按 0 排最后
                pass
        scored.append((s, oi))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in scored]


symbols = _majority_first(known_symbols())
batches = [symbols[i : i + BATCH] for i in range(0, len(symbols), BATCH)]
print(f"[分批] {len(symbols)} 品种 → {len(batches)} 批（每批 {BATCH}，批间休息 {REST}s）", flush=True)
for i, batch in enumerate(batches, 1):
    print(f"\n[批次 {i}/{len(batches)}] {batch[0]} ~ {batch[-1]}（{len(batch)} 个）", flush=True)
    sys.argv = ["fetch_tq", "--symbols", ",".join(batch), "--intervals", IV_ORDER]
    with contextlib.suppress(SystemExit):
        fetch_tq.main()
    if i < len(batches):
        print(f"[休息] {REST}s 后继续…", flush=True)
        time.sleep(REST)
print("\n[全部批次完成]", flush=True)
