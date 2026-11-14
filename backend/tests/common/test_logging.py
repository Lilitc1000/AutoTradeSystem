"""setup_logging 非破坏性与 root logger 状态隔离的回归测试。

背景：旧实现 `root.handlers.clear()` 会清掉 pytest caplog 的捕获 handler，
导致 R1 中 caplog 断言假红（日志只出现在 stdout）。这里锁定三条契约：
1. setup_logging 后 caplog 仍能捕获；
2. 重复调用不累积 ATS handler，也不动第三方 handler；
3. conftest 的 autouse fixture 在用例间恢复 root handlers/level/disable。
"""

from __future__ import annotations

import logging

import pytest

from futures_trading.common.logging import AtsStreamHandler, setup_logging

# 污染用例与恢复用例必须在同一文件内按定义顺序执行，共享此快照。
_ROOT_STATE: dict[str, int] = {}


def _ats_handlers() -> list[logging.Handler]:
    return [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, AtsStreamHandler)
    ]


def test_setup_logging_keeps_caplog_capture(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """调用 setup_logging 之后 caplog 仍能捕获（不再清空 root handlers）。"""
    caplog.set_level(logging.INFO)
    logger = setup_logging("caplog_probe")

    assert caplog.handler in logging.getLogger().handlers
    logger.warning("setup 之后仍可捕获")

    assert "setup 之后仍可捕获" in caplog.text


def test_setup_logging_repeated_calls_do_not_duplicate_handlers() -> None:
    """重复 setup 只保留一个 ATS handler，且生产格式不变。"""
    setup_logging("ats_first")
    setup_logging("ats_second", level="DEBUG")

    handlers = _ats_handlers()
    assert len(handlers) == 1
    assert handlers[0].formatter is not None
    assert "%(levelname)-8s" in handlers[0].formatter._fmt  # noqa: SLF001 - 断言生产格式不被改动


def test_setup_logging_keeps_foreign_root_handlers() -> None:
    """root 上非 ATS 的 handler（第三方/测试）必须保留。"""
    root = logging.getLogger()
    marker = logging.NullHandler()
    root.addHandler(marker)
    try:
        setup_logging("ats_foreign")
        assert marker in root.handlers
    finally:
        root.removeHandler(marker)


def test_setup_logging_pollutes_root_logger() -> None:
    """故意污染 root：若 fixture 不恢复，下一条用例会失败。"""
    root = logging.getLogger()
    _ROOT_STATE["level"] = root.level
    _ROOT_STATE["disable"] = logging.root.manager.disable

    setup_logging("polluter", level="DEBUG")
    logging.disable(logging.CRITICAL)


def test_conftest_fixture_restores_root_logging_state() -> None:
    """autouse fixture 恢复 root handlers/level/disable，防止跨用例串味。"""
    if not _ROOT_STATE:
        pytest.skip("单独运行本用例时没有前序污染状态可验证")

    root = logging.getLogger()
    assert _ats_handlers() == []
    assert root.level == _ROOT_STATE["level"]
    assert logging.root.manager.disable == _ROOT_STATE["disable"]
