"""Universe 领域/用例错误：稳定 code + HTTP 无关状态码。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class UniverseError(Exception):
    """滚动名单全局/输入错误。

    ``code`` 是设计 §2/§7 的稳定错误码；``status_code`` 由调用方（路由）映射，
    默认 422。``context`` 只放可机读补充信息，不包含账号/凭据/内部堆栈。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        context: Mapping[str, Any] | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.context = dict(context or {})
        self.path = path

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "context": dict(self.context),
        }
        if self.path is not None:
            detail["path"] = self.path
        return detail


__all__ = ["UniverseError"]
