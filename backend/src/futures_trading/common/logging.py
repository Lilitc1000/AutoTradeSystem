"""统一日志配置（进程骨架用）。"""

from __future__ import annotations

import logging
import sys


class AtsStreamHandler(logging.StreamHandler):
    """ATS 自有 stdout handler（唯一由 setup_logging 管理的 root handler）。

    用类型而不是动态属性做标记：setup_logging 只移除/替换本类实例，
    绝不触碰 pytest caplog、uvicorn 或其它第三方挂在 root 上的 handler。
    """


def _ats_handlers(root: logging.Logger) -> list[logging.Handler]:
    """返回 root 上由 ATS 管理的 handler（可能有历史遗留，需全部清理）。"""
    return [handler for handler in root.handlers if isinstance(handler, AtsStreamHandler)]


def setup_logging(process_name: str, level: str = "INFO") -> logging.Logger:
    """配置 ATS 进程日志并返回进程 logger。

    非破坏式：只替换本模块自己添加的 stdout handler，保留 root 上已有
    handler（pytest caplog、uvicorn、第三方初始化等）。重复调用不会累积
    handler：旧的 ATS handler 会先移除再挂新的（sys.stdout 被 pytest
    重定向后仍指向当前流）。

    格式：ISO 时间 + 级别 + 进程名 + 消息，输出到 stdout（容器日志收集）。
    """
    root = logging.getLogger()
    for handler in _ats_handlers(root):
        root.removeHandler(handler)
        handler.close()

    handler = AtsStreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    root.addHandler(handler)
    root.setLevel(level.upper())

    logger = logging.getLogger(process_name)
    logger.setLevel(level.upper())
    return logger
