"""迁移测试提速：把 `python -m alembic` 子进程改为进程内执行（仅作用于本目录测试）。

实测（2026-11-25）：单次子进程 710ms，其中 `import alembic` 就占 332ms；
进程内首次 290ms、之后 31ms。`mig` 车道 624s 里约 165s 是纯子进程启动开销，
进程内化后 624s → 414s。

实现要点：
1. `migrations/env.py` 用 `asyncio.run()`，而迁移测试跑在 pytest-asyncio 的活事件循环里，
   直接调用会 `RuntimeError` → 放到工作线程执行。
2. `env.py` 每次 `fileConfig()` 会重配全局日志；用 `Config.attributes["configure_logger"]=False`
   跳过，并自行挂 handler 把 alembic 日志收进缓冲区，等价于子进程的 stderr。
3. 保守解析调用参数：只识别 `-c <cfg>` 与位置参数（含 `-1` 这类相对 revision）；
   出现未知 `--flag`（如 `--sql` 离线模式）时**退回子进程**，避免改变语义。
4. `env=` 里的变量会被临时注入并完整还原（部分用例靠它注入开关）。
5. 尊重 `check=True`（失败时抛 `CalledProcessError`）。`timeout` 无法在进程内强制，忽略。
6. 依赖 CLI 输出文本 / 跨进程隔离的模块用 `ALEMBIC_SUBPROCESS_ONLY = True` 豁免。
7. 设 `ATS_ALEMBIC_SUBPROCESS=1` 可整体退回子进程（排障用）。
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import threading
import traceback
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]

_VERBS = {
    "upgrade",
    "downgrade",
    "stamp",
    "current",
    "history",
    "heads",
    "branches",
}

_STATE: dict[str, bool] = {"bypass": False}


def _parse(argv: list[str]) -> tuple[str, list[str], str] | None:
    """拆出 (verb, 位置参数, config)；无法安全解析时返回 None（退回子进程）。

    `-1` / `+1` 这类相对 revision 以 `-` 开头，必须保留为位置参数；
    未知的长选项（如 `--sql` 离线模式）一律放弃拦截。
    """
    try:
        idx = argv.index("alembic")
    except ValueError:
        return None
    rest = argv[idx + 1 :]

    config_path = "alembic.ini"
    verb: str | None = None
    args: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "-c" and index + 1 < len(rest):
            config_path = rest[index + 1]
            index += 2
            continue
        if verb is None:
            if token.startswith("--"):
                return None  # 未知长选项：不猜语义
            if token.startswith("-") and not token[1:].isdigit() and token != "-1":
                index += 1
                continue
            if token not in _VERBS:
                return None
            verb = token
            index += 1
            continue
        if token.startswith("--"):
            return None  # 例如 --sql：离线模式，必须在子进程里跑
        args.append(token)
        index += 1

    if verb is None:
        return None
    return verb, args, config_path


def _run_inprocess(
    verb: str, args: list[str], config_path: str, env_overlay: dict[str, str]
) -> tuple[int, str]:
    """在工作线程里执行 alembic 命令，返回 (returncode, 合并输出)。"""
    from alembic import command
    from alembic.config import Config

    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(logging.Formatter("%(levelname)s  [%(name)s] %(message)s"))
    alembic_logger = logging.getLogger("alembic")
    previous_level = alembic_logger.level
    alembic_logger.setLevel(logging.INFO)
    alembic_logger.addHandler(handler)

    saved_env: dict[str, str | None] = {}
    for key, value in env_overlay.items():
        if key == "PYTHONPATH":
            continue  # 进程内无需 PYTHONPATH，注入反而污染
        saved_env[key] = os.environ.get(key)
        os.environ[key] = value

    status: dict[str, int] = {"rc": 0}

    def work() -> None:
        try:
            config = Config(str(BACKEND_DIR / config_path))
            config.attributes["configure_logger"] = False
            url = os.environ.get("DATABASE_URL", "")
            if url:
                config.set_main_option("sqlalchemy.url", url)
            getattr(command, verb)(config, *args)
        except SystemExit as exc:  # alembic 用 SystemExit 表示命令失败
            status["rc"] = int(exc.code or 1)
            buffer.write(f"SystemExit: {exc.code}\n")
        except BaseException:  # noqa: BLE001  与子进程一致：异常即失败并把栈写进输出
            status["rc"] = 1
            buffer.write(traceback.format_exc())

    try:
        worker = threading.Thread(target=work, name=f"alembic-{verb}")
        worker.start()
        worker.join()
    finally:
        alembic_logger.removeHandler(handler)
        alembic_logger.setLevel(previous_level)
        for key, previous in saved_env.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
    return status["rc"], buffer.getvalue()


_ORIGINAL_RUN = subprocess.run


def _patched_run(args: Any, *rest: Any, **kwargs: Any) -> Any:
    if _STATE["bypass"]:
        return _ORIGINAL_RUN(args, *rest, **kwargs)
    argv = list(args) if isinstance(args, (list, tuple)) else None
    if not argv or "-m" not in argv:
        return _ORIGINAL_RUN(args, *rest, **kwargs)
    parsed = _parse(argv)
    if parsed is None:
        return _ORIGINAL_RUN(args, *rest, **kwargs)

    verb, extra, config_path = parsed
    env_overlay = dict(kwargs.get("env") or os.environ)
    code, output = _run_inprocess(verb, extra, config_path, env_overlay)
    if kwargs.get("check") and code != 0:
        raise subprocess.CalledProcessError(code, args, output="", stderr=output)
    return subprocess.CompletedProcess(args, code, stdout="", stderr=output)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """模块级豁免：`ALEMBIC_SUBPROCESS_ONLY = True` 的模块保持子进程语义。

    这类用例验证的是 CLI 输出文本 / 跨进程隔离（fail-closed 降级），
    进程内执行会改变它们的语义，必须留在子进程。
    """
    _STATE["bypass"] = bool(getattr(item.module, "ALEMBIC_SUBPROCESS_ONLY", False))


@pytest.fixture(scope="session", autouse=True)
def _alembic_inprocess() -> Any:
    """整个 persistence 会话期间拦截 alembic 子进程（可用环境变量关闭）。"""
    if os.getenv("ATS_ALEMBIC_SUBPROCESS") == "1":
        yield
        return
    subprocess.run = _patched_run  # type: ignore[assignment]
    try:
        yield
    finally:
        subprocess.run = _ORIGINAL_RUN  # type: ignore[assignment]
