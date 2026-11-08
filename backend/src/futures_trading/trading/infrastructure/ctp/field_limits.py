"""CTP 协议字段的 UTF-8 字节长度上限与统一校验（F-115）。

CTP 的 SWIG setter 按 **UTF-8 字节**限制定长 char 数组：
- ``user_id`` 同时写入 UserID(char[16]) 与 InvestorID(char[13])，有效上限
  是两者中更短的 **12 字节**；
- ``broker_id`` ≤10、``app_id`` ≤32、``auth_code`` ≤16、``password`` ≤40。

超长在 worker 给 SWIG field 赋值时抛 TypeError，父进程只会把它当临时故障
反复重建 worker（60s 一次）。因此 service / worker 共用本模块，在入口
fail-fast；错误信息只含字段名、上限与实际字节数，**绝不回显密码或认证码
内容**。

校验按**实际使用路径**分组：md（行情）登录只写 BrokerID/UserID/Password，
不使用 AppID/AuthCode；td（交易）认证才用全字段。这样 md_gateway 不会因
账号里无关的 auth_code/app_id 超长被误杀（F-115 复审）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ....common.errors import ValidationError

# CTP 字段 → 有效字节上限（按 UTF-8 编码计算，而非字符数）。
# user_id 的有效上限取 InvestorID(char[13]) 的 12 字节（UserID 为 char[16]）。
CTP_FIELD_LIMITS: dict[str, int] = {
    "user_id": 12,
    "broker_id": 10,
    "app_id": 32,
    "auth_code": 16,
    "password": 40,
}

# 用户可见的错误文案；字段名单独拼进消息，便于对照柜台配置。
CTP_FIELD_LABELS: dict[str, str] = {
    "user_id": "资金账号",
    "broker_id": "经纪商代码",
    "app_id": "应用标识",
    "auth_code": "认证码",
    "password": "交易密码",
}

# 各路径实际写入 SWIG field 的字段（md 登录不触碰 AppID/AuthCode）。
CTP_MD_FIELDS: tuple[str, ...] = ("broker_id", "user_id", "password")
CTP_TD_FIELDS: tuple[str, ...] = ("broker_id", "user_id", "password", "app_id", "auth_code")


def utf8_byte_length(value: str | bytes) -> int:
    """按 UTF-8 计算字节长度（中文等多字节字符不能按字符数判断）。"""
    if isinstance(value, bytes):
        return len(value)
    return len(value.encode("utf-8"))


def ctp_field_error(field: str, value: Any) -> str | None:
    """返回字段超长的可读错误；合法或空值返回 None。

    空值（None/空串）只跳过长度校验，必填语义由 service 承担：auth_code
    创建必填、编辑不可清空；字节上限 16。错误只包含字段名、上限和实际
    字节数，不包含字段值本身。
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        length = len(value)
    else:
        text = value if isinstance(value, str) else str(value)
        if text == "":
            return None
        length = utf8_byte_length(text)
    limit = CTP_FIELD_LIMITS.get(field)
    if limit is None or length <= limit:
        return None
    label = CTP_FIELD_LABELS.get(field, field)
    return f"{label}（{field}）超过 CTP 上限：{length} 字节 > {limit} 字节（UTF-8 编码）"


def validate_ctp_field(field: str, value: Any) -> None:
    """校验单个 CTP 字段；超长抛 ``ValidationError``（路由层映射 422）。"""
    error = ctp_field_error(field, value)
    if error is not None:
        raise ValidationError(error)


def validate_ctp_fields(values: Mapping[str, Any]) -> None:
    """校验映射中出现的 CTP 字段（缺失字段跳过，空值跳过）。"""
    for field in CTP_FIELD_LIMITS:
        if field in values:
            validate_ctp_field(field, values[field])


def validate_ctp_config(config: object, *, mode: str = "td") -> None:
    """按使用路径校验 CtpConfig 或同结构配置对象；缺失属性按未设置跳过。

    ``mode="md"`` 只校验行情登录实际使用的 broker_id/user_id/password，
    ``mode="td"``（默认）校验交易认证链使用的全部字段。
    """
    fields = CTP_MD_FIELDS if mode == "md" else CTP_TD_FIELDS
    validate_ctp_fields({field: getattr(config, field, None) for field in fields})
