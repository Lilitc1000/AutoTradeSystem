"""按交易日窗口修复 Parquet 的脚本共享 argparse 参数与窗口解析。

``repair_bar_contract_labels.py`` / ``repair_bar_series.py`` 的
``--days`` / ``--start`` / ``--end`` / ``--intervals`` / ``--report-json`` /
``--backup-root`` 参数与窗口解析必须同口径（夜盘归下一交易日、默认最近 7 天），
集中在这里避免两套漂移；脚本只保留自己的业务参数（映射/品种等）。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path

from scripts.repair.manifest_rollback import add_common_repair_args


def positive_int(value: str) -> int:
    """argparse 正整数类型（0/负数/非数字直接报错）。"""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须为正整数: {value}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"必须为正整数: {value}")
    return parsed


def iso_date(value: str) -> date:
    """argparse 日期类型：只接受 ``YYYY-MM-DD``。"""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"日期必须为 YYYY-MM-DD: {value}") from exc


def add_window_args(
    parser: argparse.ArgumentParser,
    *,
    default_days: int,
    intervals: Sequence[str],
    backup_subdir: Path,
) -> None:
    """注册窗口/报告/备份参数与 ``--apply/--dry-run/--rollback``。"""
    parser.add_argument(
        "--days",
        type=positive_int,
        default=None,
        help=f"最近 N 个自然日（默认 {default_days}；与 --start/--end 互斥）",
    )
    parser.add_argument(
        "--start", type=iso_date, required=False, help="起始交易日（含，需与 --end 同用）"
    )
    parser.add_argument(
        "--end", type=iso_date, required=False, help="结束交易日（含，需与 --start 同用）"
    )
    parser.add_argument(
        "--intervals",
        default="",
        help=f"逗号分隔周期（默认 {','.join(intervals)}）",
    )
    parser.add_argument("--report-json", default="", help="报告 JSON 路径")
    parser.add_argument(
        "--backup-root",
        default="",
        help=f"备份根目录（默认 <data-root>/{backup_subdir.as_posix()}）",
    )
    add_common_repair_args(parser)


def resolve_window(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    today: date | None,
    *,
    default_days: int,
) -> tuple[date, date]:
    """解析 ``--days`` 或 ``--start/--end``，返回交易日闭区间。"""
    explicit_window = args.start is not None or args.end is not None
    if explicit_window:
        if args.days is not None:
            parser.error("--days 与 --start/--end 互斥")
        if args.start is None or args.end is None:
            parser.error("--start/--end 必须同时提供")
        if args.start > args.end:
            parser.error("--start 不能晚于 --end")
        return args.start, args.end
    days = args.days if args.days is not None else default_days
    end = today or datetime.now().date()
    return end - timedelta(days=days - 1), end


def resolve_intervals(args: argparse.Namespace, default: Sequence[str]) -> set[str]:
    """逗号分隔周期；空值回退默认集合。"""
    return {
        item.strip() for item in args.intervals.split(",") if item.strip()
    } or set(default)
