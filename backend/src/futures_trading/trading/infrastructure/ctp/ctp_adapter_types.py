"""CTP 适配器共享类型、常量与无状态 helper。

本模块是 ``adapters.py`` 拆分后的最低层：只依赖标准库与 common/errors，
不 import 任何适配器实现，供行情/交易/查询/回报模块单向复用。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

from ....common.errors import ValidationError

# 日志通道沿用原 adapters 模块名：caplog、运维过滤与既有告警规则都按该名匹配，
# 拆分不得改变可观测面。
logger = logging.getLogger("futures_trading.trading.infrastructure.ctp.adapters")

# F-114：worker 连续异常退出（窗口外 4097/认证失败）时的重启退避。
# 首次失败立即重建（尽快自愈），之后 2/4/8/… 直至上限 60s，避免重启风暴；
# 任一 READY 都会把失败计数归零。上限必须在 CTP 柜台连接保留时间（1-2 分钟）
# 之内，保证窗口恢复后一个周期内即可重新认证/登录。
_RESTART_BACKOFF_BASE = 2.0
_RESTART_BACKOFF_MAX = 60.0

# 撤单请求的“正常失败”——柜台报单已全成交/已撤销/已终结，不能再撤。
# 这类结果只记录日志与投影，不得写入 reject_reason（reject_reason 仅表示
# 拒单原因，SUBMITTED 状态残留“撤单错误”会污染拒单语义）。
_BENIGN_CANCEL_ERROR_IDS = frozenset({26})
_BENIGN_CANCEL_KEYWORDS = ("已全成交", "已撤销", "不能再撤", "不可撤", "已终结")

# 柜台 OnRtnOrder 拒单时 StatusMsg 可能为空。拒单必须留下可读、
# 可区分的占位原因（后续 OnRspOrderInsert/OnErrRtnOrderInsert 带真实
# ErrorID/ErrorMsg 到达时替换），否则 orders.reject_reason 为 NULL，
# 审计与 API 展示无法解释拒单。纯映射函数在 mapping.py，供 broker_sync 复用。


def _is_benign_cancel_error(error_id: Any, error_msg: Any) -> bool:
    """CTP 撤单错误是否为“已终结/不可撤”的正常结果。"""
    try:
        if int(error_id) in _BENIGN_CANCEL_ERROR_IDS:
            return True
    except (TypeError, ValueError):
        pass
    text = str(error_msg or "")
    return any(keyword in text for keyword in _BENIGN_CANCEL_KEYWORDS)


def _load_ctp() -> tuple[Any, Any]:
    """懒加载 CTP API（返回 (md_api, trade_api) 模块）。"""
    try:
        from openctp_ctp import thostmduserapi as md_api
        from openctp_ctp import thosttraderapi as td_api
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError(
            "openctp_ctp 未安装或不可加载（Linux C++ 扩展）。"
            "M2-b 联调前执行: pip install openctp-ctp 并确认容器 locale 正常"
        ) from exc
    return md_api, td_api


def _to_field(values: dict[str, Any], field_cls: type[Any]) -> Any:
    """dict → CTP 字段对象（SWIG 入参要求结构体，非 dict）。"""
    field = field_cls()
    for key, value in values.items():
        if value is None:
            continue
        setattr(field, key, value)
    return field


# 结算单查询持 `_query_lock` 的最长时限。该锁同时串行资金/持仓/委托查询；
# 30s 会让连续超时拖住对账/资金页，此处收紧为 10s（work 内查询 15s 上限，
# 网关有独立 30s task 超时兜底）。
SETTLEMENT_QUERY_TIMEOUT_SECONDS = 10.0


def _ctp_trading_day(value: str | date | datetime | None) -> str:
    """TradingDay → ``YYYYMMDD``（空=柜台最近一份）；非法值抛 ValidationError。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    if not text:
        return ""
    digits = text.replace("-", "").replace("/", "")
    if len(digits) == 8 and digits.isdigit():
        try:
            return datetime.strptime(digits, "%Y%m%d").strftime("%Y%m%d")
        except ValueError as exc:
            raise ValidationError(f"TradingDay 不是合法日期：{text!r}") from exc
    try:
        return datetime.fromisoformat(text).strftime("%Y%m%d")
    except ValueError as exc:
        raise ValidationError(f"TradingDay 必须为 YYYYMMDD：{text!r}") from exc


def _field_to_dict(field: Any) -> dict[str, Any]:
    """CTP 字段对象 → dict（取所有非私有属性）。"""
    if field is None:
        return {}
    return {k: getattr(field, k) for k in dir(field) if not k.startswith("_") and not callable(getattr(field, k, None))}
