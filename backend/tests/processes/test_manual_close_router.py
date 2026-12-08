"""F-10 A：人工平仓任务路由（202 受理、错误码映射、内部查询/取消）。

直接调用路由函数（测试环境无 httpx）；业务逻辑在
``test_manual_close_service.py`` 用真实 PG 覆盖，本文件只验证 HTTP 契约。
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.trading.application.execution.manual_close_service import ManualCloseError
from futures_trading.trading.router import close_tasks as router_module

pytestmark = pytest.mark.asyncio


def _user(*, username: str = "mc-router", role: str = "user", user_id: int = 7) -> Any:
    return SimpleNamespace(id=user_id, username=username, role=role)


def _payload(**overrides: Any) -> router_module.CloseTaskCreate:
    values: dict[str, Any] = {
        "contract": "rb2701",
        "direction": "SHORT",
        "offset": "CLOSE",
        "quantity": 3,
        "price_type": "MARKET",
        "limit_price": None,
        "client_request_id": "req-router-1",
    }
    values.update(overrides)
    return router_module.CloseTaskCreate(**values)


async def test_create_task_returns_accepted_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    expected = {
        "accepted": True,
        "task_id": "abc123",
        "status": "PENDING",
        "plan_state": "PLANNED",
        "contract": "rb2701",
        "legs": [{"offset": "CLOSE", "planned_quantity": "3"}],
        "note": "已受理，后台自动处理",
    }

    async def _create(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(router_module, "create_close_task", _create)

    result = await router_module.create_task(_payload(), _user())

    assert result == expected
    assert captured["owner_id"] == 7
    assert captured["actor"] == "mc-router"
    request = captured["request"]
    assert request.contract == "rb2701"
    assert request.direction == "SHORT"
    assert request.offset == "CLOSE"
    assert request.quantity == 3
    assert request.price_type == "MARKET"
    assert request.client_request_id == "req-router-1"
    assert request.limit_price is None


@pytest.mark.parametrize(
    ("status_code", "code"),
    [
        (409, "CLOSE_TASK_ACTIVE"),
        (409, "CLOSE_IN_FLIGHT"),
        (409, "CLOSE_NOT_AVAILABLE"),
        (400, "CLOSE_INSUFFICIENT"),
        (503, "CLOSE_TASK_UNAVAILABLE"),
    ],
)
async def test_create_maps_manual_close_error_to_http(
    monkeypatch: pytest.MonkeyPatch, status_code: int, code: str
) -> None:
    async def _create(**_kwargs: Any) -> dict[str, Any]:
        raise ManualCloseError(
            status_code, code, "处理中", contract="rb2701", remaining="0"
        )

    monkeypatch.setattr(router_module, "create_close_task", _create)

    with pytest.raises(HTTPException) as excinfo:
        await router_module.create_task(_payload(), _user())

    assert excinfo.value.status_code == status_code
    detail = excinfo.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == code
    assert detail["message"] == "处理中"
    assert detail["context"]["contract"] == "rb2701"
    assert detail["context"]["remaining"] == "0"


async def test_get_task_maps_not_found_and_passes_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _get(task_id: str, **kwargs: Any) -> dict[str, Any]:
        captured["task_id"] = task_id
        captured.update(kwargs)
        return {"task_id": task_id, "status": "PENDING"}

    monkeypatch.setattr(router_module, "get_close_task", _get)

    result = await router_module.get_task("task-1", _user(role="admin"))
    assert result["task_id"] == "task-1"
    assert captured["owner_id"] == 7
    assert captured["is_admin"] is True

    async def _missing(_task_id: str, **_kwargs: Any) -> dict[str, Any]:
        raise ManualCloseError(404, "CLOSE_TASK_NOT_FOUND", "平仓任务不存在")

    monkeypatch.setattr(router_module, "get_close_task", _missing)
    with pytest.raises(HTTPException) as excinfo:
        await router_module.get_task("missing", _user())
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["code"] == "CLOSE_TASK_NOT_FOUND"


async def test_cancel_delegates_and_is_internal_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _cancel(task_id: str, **kwargs: Any) -> dict[str, Any]:
        captured["task_id"] = task_id
        captured.update(kwargs)
        return {"task_id": task_id, "status": "CANCELLED", "cancelled": True}

    monkeypatch.setattr(router_module, "cancel_close_task", _cancel)

    result = await router_module.cancel_task("task-2", _user(username="ops"))
    assert result["cancelled"] is True
    assert captured == {
        "task_id": "task-2",
        "actor": "ops",
        "owner_id": 7,
        "is_admin": False,
    }


async def test_list_passes_status_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def _list(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"close_tasks": [{"task_id": "t1"}]}

    monkeypatch.setattr(router_module, "list_close_tasks", _list)

    result = await router_module.list_tasks(_user(), status="active", limit=10)
    assert result == {"close_tasks": [{"task_id": "t1"}]}
    assert captured == {
        "owner_id": 7,
        "is_admin": False,
        "status": "active",
        "limit": 10,
    }


async def test_create_model_rejects_open_and_bad_offset() -> None:
    with pytest.raises(ValueError):
        _payload(offset="OPEN")
    with pytest.raises(ValueError):
        _payload(direction="BUY")
    with pytest.raises(ValueError):
        _payload(quantity=0)
    # 限价单缺价格由服务层返回 400（与旧手动单一致），模型层不强制。
    assert _payload(price_type="LIMIT", limit_price=Decimal("3000")).limit_price == Decimal("3000")
