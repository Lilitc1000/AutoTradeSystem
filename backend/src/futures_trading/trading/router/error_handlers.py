"""FastAPI 请求校验错误（422）的统一脱敏处理（F-115）。

FastAPI 默认的 ``RequestValidationError`` 处理器会把 Pydantic 错误条目原样
序列化，其中 ``input`` 是**提交的原始值**（缺失字段时甚至是整个 body），
``ctx`` 也可能带出异常对象。账号创建/编辑请求含 password/auth_code，默认
响应会把明文回显给调用方并可能落日志。

这里只保留 ``loc`` / ``msg`` / ``type`` 三个键：前端仍能按字段翻译错误，
响应体与访问日志不会出现任何提交值。校验本身的必填/长度规则由
``AccountService`` 承接（错误文案只含字段名、上限与字节数）。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


def sanitized_validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    """提取可安全返回的校验错误字段（丢弃 input/ctx/url 等原始提交值）。"""
    details: list[dict[str, Any]] = []
    for error in exc.errors():
        loc = error.get("loc", ())
        details.append(
            {
                "loc": list(loc) if isinstance(loc, (list, tuple)) else [loc],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
        )
    return details


async def validation_exception_handler(
    _request: Request, exc: Exception
) -> JSONResponse:
    """422 统一响应：只含字段位置/说明/类型，不回显请求体。

    签名用 ``Exception`` 以匹配 Starlette ``add_exception_handler`` 的类型
    约定；该 handler 只在 ``RequestValidationError`` 上注册。
    """
    details = (
        sanitized_validation_details(exc)
        if isinstance(exc, RequestValidationError)
        else []
    )
    return JSONResponse(status_code=422, content={"detail": details})
