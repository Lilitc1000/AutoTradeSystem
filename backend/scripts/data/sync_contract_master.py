"""合约主数据 TQ 批量同步 CLI：挂牌/到期/涨跌停/tick/乘数 → ``contract_masters``。

用法（容器/仓库根，带 ``PYTHONPATH=src``）：
    python3 scripts/data/sync_contract_master.py --dry-run --limit 20
    python3 scripts/data/sync_contract_master.py --batch-size 100

数据来源（TQ 补充，CTP 为运行时权威生命周期源）：
- ``api.query_quotes(ins_class="FUTURE", expired=False)`` 取未下市期货合约列表；
- 分批 ``api.query_symbol_info(batch)`` 取 ``expired/expire_datetime/upper_limit/
  lower_limit/price_tick/volume_multiple/max_limit_order_volume/min_limit_order_volume``；
- 同时取 ``open_limit/open_max_limit_order_volume/open_min_limit_order_volume/
  open_max_market_order_volume/open_min_market_order_volume``（开仓限额日参数）；
- ``expire_datetime`` 兼容秒/毫秒/纳秒时间戳与 datetime，统一转 Asia/Shanghai 日期；
- NaN/缺失/非法值转 None（不覆盖已有字段）；单批异常跳过并告警，不中断其他批次；
- 幂等 upsert 走 ``application/execution/contract_master.upsert_contract_masters``
  （source=TQ；不覆盖已有 CTP 生命周期/日期权威字段）；
- 成功全量同步后更新 ``last_seen_tq_at``、清零/推进 ``tq_absent_count``；该计数
  仅用于观测 TQ 覆盖度，**不**按 TQ 缺席降级 DELISTED（TQ 名单不等于全市场挂牌，
  交易状态/生命周期以 CTP 为准）；批次失败、空结果或 ``--limit`` 部分快照不推进
  缺席计数；成功同步同时执行到期日降级。

凭据加载与 ``fetch_tq.py`` 同源（环境变量或 ``.devcontainer/.env``，TQ_USER/TQ_PASS）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from futures_trading.common.beijing_time import now_cst, to_cst
from futures_trading.common.tq_credentials import load_tq_credentials
from futures_trading.trading.application.execution.contract_master import (
    DOMESTIC_FUTURES_EXCHANGES,
    LIFE_EXPIRED,
    LIFE_TRADING,
    SOURCE_TQ,
    ContractMasterInput,
    bare_contract_code,
    canonical_symbol,
    upsert_contract_masters,
)

DEFAULT_BATCH_SIZE = 100


def _load_credentials() -> tuple[str, str]:
    return load_tq_credentials(Path(__file__).resolve().parents[3] / ".devcontainer" / ".env")


def _is_nan(value: Any) -> bool:
    try:
        return bool(math.isnan(value))
    except (TypeError, ValueError):
        return False


def _optional_decimal(value: Any, *, positive: bool = False) -> Decimal | None:
    if value is None or _is_nan(value):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite():
        return None
    if positive and number <= 0:
        return None
    return number


def _optional_int(value: Any, *, positive: bool = False) -> int | None:
    if value is None or _is_nan(value):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if positive and number <= 0:
        return None
    return number


def _optional_bool(value: Any) -> bool | None:
    if value is None or _is_nan(value):
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes"}:
            return True
        if text in {"false", "0", "no"}:
            return False
        return None
    try:
        return bool(value)
    except (TypeError, ValueError):
        return None


def tq_expire_date(value: Any) -> date | None:
    """TQ ``expire_datetime`` → Asia/Shanghai 自然日；NaN/缺失/非法返回 None。"""
    if value is None or _is_nan(value):
        return None
    try:
        if isinstance(value, datetime):
            return to_cst(value).date()
        if isinstance(value, date):
            return value
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        # TQ 不同接口/版本可能返回秒/毫秒/微秒/纳秒级 epoch；按量级归一为秒。
        if number > 1e17:
            seconds = number / 1_000_000_000
        elif number > 1e14:
            seconds = number / 1_000_000
        elif number > 1e11:
            seconds = number / 1_000
        else:
            seconds = number
        return to_cst(datetime.fromtimestamp(seconds, tz=UTC)).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)):
        return value
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_value(item())
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _raw_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): _json_value(value) for key, value in row.items()}


def parse_tq_symbol_info(rows: Sequence[Mapping[str, Any]], *, today: date | None = None) -> list[ContractMasterInput]:
    """把 ``query_symbol_info`` 的行（DataFrame records）解析为 ContractMasterInput。"""
    current_day = today or now_cst().date()
    records: list[ContractMasterInput] = []
    for row in rows:
        raw_instrument_id = str(row.get("instrument_id") or "").strip()
        # TQ query_symbol_info 的 instrument_id 可能是 SHFE.ag2702 / CFFEX.IC2701 /
        # CZCE.SF703 形式；主数据主键必须写裸代码（与 OrderCommand.contract 一致）。
        prefix = raw_instrument_id.rsplit(".", 1)[0].strip().upper() if "." in raw_instrument_id else ""
        contract = bare_contract_code(raw_instrument_id)
        exchange = str(row.get("exchange_id") or "").strip().upper() or prefix
        if exchange not in DOMESTIC_FUTURES_EXCHANGES:
            continue
        symbol = canonical_symbol(str(row.get("product_id") or "").strip())
        if not contract or not symbol or not exchange:
            continue
        expire_date = tq_expire_date(row.get("expire_datetime"))
        expired = _optional_bool(row.get("expired"))
        if expired is None and expire_date is not None:
            expired = expire_date < current_day
        if expired is not None:
            is_trading = not expired
            life_phase = LIFE_EXPIRED if expired else LIFE_TRADING
        else:
            is_trading = None
            life_phase = None
        name = str(row.get("instrument_name") or row.get("name") or symbol or contract).strip()
        records.append(
            ContractMasterInput(
                exchange=exchange,
                contract=contract,
                symbol=symbol,
                name=name,
                tick_size=_optional_decimal(row.get("price_tick"), positive=True),
                multiplier=_optional_decimal(row.get("volume_multiple"), positive=True),
                expire_date=expire_date,
                life_phase=life_phase,
                is_trading=is_trading,
                upper_limit=_optional_decimal(row.get("upper_limit"), positive=True),
                lower_limit=_optional_decimal(row.get("lower_limit"), positive=True),
                max_limit_order_volume=_optional_int(row.get("max_limit_order_volume"), positive=True),
                min_limit_order_volume=_optional_int(row.get("min_limit_order_volume"), positive=True),
                open_limit=_optional_decimal(row.get("open_limit"), positive=True),
                open_max_limit_order_volume=_optional_decimal(row.get("open_max_limit_order_volume"), positive=True),
                open_min_limit_order_volume=_optional_decimal(row.get("open_min_limit_order_volume"), positive=True),
                open_max_market_order_volume=_optional_decimal(row.get("open_max_market_order_volume"), positive=True),
                open_min_market_order_volume=_optional_decimal(row.get("open_min_market_order_volume"), positive=True),
                raw=_raw_row(row),
            )
        )
    return records


def _rows_from_symbol_info(result: Any) -> list[Mapping[str, Any]]:
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        try:
            rows = to_dict("records")
        except TypeError:
            rows = to_dict(orient="records")
        return [dict(item) for item in rows]
    if isinstance(result, Mapping):
        return [dict(result)]
    return [dict(item) for item in (result or [])]


def collect_tq_contracts(
    api: Any,
    *,
    limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    errors: list[str] | None = None,
) -> list[ContractMasterInput]:
    """通过 TQ API 拉取当前未下市期货合约并解析（按 symbol 排序、分批查询）。

    ``errors`` 可选：批次失败时追加错误标记，供 CLI 判定本次不是完整成功同步。
    """
    raw_symbols = api.query_quotes(ins_class="FUTURE", expired=False) or []
    symbols = sorted({str(item) for item in raw_symbols if str(item).strip()})
    if limit is not None and limit >= 0:
        symbols = symbols[:limit]
    if not symbols:
        return []
    size = max(1, int(batch_size))
    records: list[ContractMasterInput] = []
    for start in range(0, len(symbols), size):
        batch = symbols[start : start + size]
        rows: list[dict[str, Any]] | None = None
        with contextlib.suppress(Exception):
            rows = _rows_from_symbol_info(api.query_symbol_info(batch))
        if rows is None:
            message = f"query_symbol_info 批次失败（{start}..{start + len(batch)}），已跳过"
            print(f"[warn] {message}", file=sys.stderr)
            if errors is not None:
                errors.append(message)
            continue
        records.extend(parse_tq_symbol_info(rows))
    return records


def _print_summary(records: Sequence[ContractMasterInput]) -> None:
    by_exchange: dict[str, int] = {}
    for record in records:
        by_exchange[record.exchange] = by_exchange.get(record.exchange, 0) + 1
    print(f"合约主数据解析完成：{len(records)} 条；按交易所：{dict(sorted(by_exchange.items()))}")


async def _upsert(records: Sequence[ContractMasterInput], *, full_snapshot: bool = True) -> int:
    from futures_trading.trading.infrastructure.persistence.database import Database

    db = Database()
    try:
        return await upsert_contract_masters(
            db,
            records,
            source=SOURCE_TQ,
            mark_absence=full_snapshot,
        )
    finally:
        await db.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="同步 TQ 合约主数据（tick/乘数/到期/涨跌停）")
    parser.add_argument("--dry-run", action="store_true", help="只拉取/解析并打印摘要，不写数据库")
    parser.add_argument("--limit", type=int, default=None, help="最多处理前 N 个合约（便于测试/冒烟）")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="query_symbol_info 每批合约数")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    user, pwd = _load_credentials()
    if not user or not pwd:
        print(
            "[错误] 缺少 TQSDK 账号：请设置 TQ_USER/TQ_PASS 环境变量或写入 .devcontainer/.env",
            file=sys.stderr,
        )
        return 2
    try:
        from tqsdk import TqApi, TqAuth
    except ImportError:
        print("[错误] 未安装 tqsdk：pip install tqsdk", file=sys.stderr)
        return 2
    api: Any = None
    records: list[ContractMasterInput] | None = None
    errors: list[str] = []
    try:
        with contextlib.suppress(Exception):
            api = TqApi(auth=TqAuth(user, pwd))
            records = collect_tq_contracts(
                api,
                limit=args.limit,
                batch_size=args.batch_size,
                errors=errors,
            )
    finally:
        if api is not None:
            with contextlib.suppress(Exception):
                api.close()
    if records is None or errors:
        print(
            "[错误] TQ 合约主数据同步失败（存在批次失败或不完整结果），未写库、未推进缺席计数",
            file=sys.stderr,
        )
        return 1
    if not records:
        print("[错误] TQ 合约主数据同步为空，未写库、未推进缺席计数", file=sys.stderr)
        return 1
    _print_summary(records)
    if args.dry_run:
        print("[dry-run] 不写数据库")
        return 0
    count: int | None = None
    with contextlib.suppress(Exception):
        if args.limit is None:
            count = asyncio.run(_upsert(records))
        else:
            # --limit 是部分快照：只更新可见字段与到期，不推进缺席计数。
            count = asyncio.run(_upsert(records, full_snapshot=False))
    if count is None:
        print("[错误] 合约主数据写入失败：请检查数据库连接与迁移状态", file=sys.stderr)
        return 1
    print(f"已 upsert 合约主数据：{count} 条（source={SOURCE_TQ}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
