"""参数扫描投递编排（API 侧薄层，S8b）。

本模块是 application 层薄编排（仿 ``strategy/dry_run/gate.py``）：

- **不在 API 执行用户代码**：只把已预检的扫描请求与成本快照交给注入的
  scan client；默认实现来自 infrastructure（Redis），测试可注入 fake。
- **单一入口**：``submit_scan`` 供 ``router/backtest.py`` 调用。
- **fail-closed**：客户端的不可用/队列满/超时/协议错误/worker 结构化失败
  一律转换为 ``ScanRequestError``（携带 HTTP 无关的 status/code/context），
  绝不返回空结果、绝不静默降级。

worker 执行与沙箱语义仍归 ``backtest_worker`` + ``run_sandboxed_scan``。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from ....infrastructure.backtest.scan_client import (
    RedisScanClient,
    ScanBusy,
    ScanExecutionFailed,
    ScanProtocol,
    ScanTimeout,
    ScanTooLarge,
    ScanUnavailable,
)
from .scan import ScanRequestError


@runtime_checkable
class ScanClient(Protocol):
    """扫描投递 client 最小契约；测试/组合根注入。"""

    async def submit(
        self, raw: Mapping[str, Any], cost_snapshot: Mapping[str, Any]
    ) -> dict[str, Any]: ...


def default_scan_client() -> ScanClient:
    """组合根默认实现；conftest 在单测中替换为 fake。"""
    return RedisScanClient()


async def submit_scan(
    raw: Mapping[str, Any],
    cost_snapshot: Mapping[str, Any],
    *,
    client: ScanClient | None = None,
) -> dict[str, Any]:
    """投递扫描并等待结果；失败一律抛 ``ScanRequestError``（不返回半成品）。"""
    resolved = client if client is not None else default_scan_client()
    try:
        return await resolved.submit(dict(raw), dict(cost_snapshot))
    except ScanTooLarge as exc:
        raise _error(413, "SCAN_TOO_LARGE", str(exc)) from exc
    except ScanBusy as exc:
        raise _error(429, "SCAN_BUSY", str(exc)) from exc
    except ScanTimeout as exc:
        raise _error(504, "SCAN_TIMEOUT", str(exc)) from exc
    except ScanProtocol as exc:
        raise _error(
            503, "SCAN_PROTOCOL_INVALID", f"扫描响应协议不合法：{exc}"
        ) from exc
    except ScanUnavailable as exc:
        raise _error(503, "SCAN_UNAVAILABLE", str(exc)) from exc
    except ScanExecutionFailed as exc:
        raise ScanRequestError(
            exc.code,
            exc.message,
            status_code=exc.status_code,
            **exc.context,
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 任何传输异常都 fail-closed
        raise _error(
            503, "SCAN_UNAVAILABLE", f"扫描投递异常：{type(exc).__name__}"
        ) from exc


def _error(status: int, code: str, message: str) -> ScanRequestError:
    return ScanRequestError(code, message, status_code=status)


__all__ = [
    "ScanClient",
    "default_scan_client",
    "submit_scan",
]
