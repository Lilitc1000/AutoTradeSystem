"""应用配置（pydantic-settings）。

优先级：进程环境变量 > .env 文件 > 默认值。
.env 定位：优先仓库根的 .devcontainer/.env（按本文件位置回溯，与 cwd 无关——
进程从任何目录启动都能加载到）；开发环境密钥由 ensure_env.py 生成。
绝不回落到硬编码生产值。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_env_file() -> str:
    """定位 .env：repo 根的 .devcontainer/.env（本文件回溯 4 层），
    回退到 cwd 的 .env（兼容直接运行场景）。"""
    candidate = Path(__file__).resolve().parents[4] / ".devcontainer" / ".env"
    if candidate.exists():
        return str(candidate)
    return ".env"


class Settings(BaseSettings):
    """全局配置。"""

    model_config = SettingsConfigDict(
        env_file=_default_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "dev"

    # 容器内地址（compose 服务名）；compose 会注入完整连接串
    database_url: str = "postgresql+asyncpg://autotrade:autotrade@db:5432/autotrade"
    redis_url: str = "redis://:autotrade@redis:6379"
    redis_key_prefix: str = "autotrade"

    # CTP / SimNow（M2-b 联调；凭证走 .env，M3 迁入 settings 页加密存储）
    # SimNow 2025-06 迁址：第一套(仿真) 30011/30001 跟随交易时段（默认）；
    # 7x24 40011/40001 仅 16:00~次日09:00 服务（深夜非交易时段联调用）
    simnow_user_id: str = ""
    simnow_password: str = ""
    simnow_app_id: str = "simnow_client_test"
    simnow_auth_code: str = "0000000000000000"
    ctp_broker_id: str = "9999"
    ctp_md_front: str = "tcp://182.254.243.31:30011"
    ctp_trade_front: str = "tcp://182.254.243.31:30001"
    # 凭证加密密钥（Fernet，M3-e 账号体系）——空则账号保存被拒（回落 .env）
    settings_encryption_key: str = ""

    # Web 工作台鉴权（P0）
    # 会话签名密钥——空则进程内随机（重启后全部掉线，见 common/security）；
    # 生产在 .env 固化（生成：python -c "import secrets; print(secrets.token_hex(32))"）
    jwt_secret_key: str = ""
    web_session_days: int = 7  # 会话有效期（天）
    web_cookie_secure: bool = False  # 反代终止 TLS 后改 True（HTTPS only cookie）

    # 账户估算初始资金（P1：本地估算口径的起点；ATS_INITIAL_CAPITAL 可覆盖）
    initial_capital: Decimal = Decimal("1000000")

    # F-10 人工平仓异步任务（F10-A 只落契约；执行器 F10-B）。
    # feature flag 默认关闭：旧端点 POST /api/trading/orders 仍走同步路径，
    # F10-C 切换后由该开关回滚一个版本（设计 §7.4）。
    manual_close_async_enabled: bool = False
    # 同一任务真实失败（RETRYABLE）上限；WAIT/UNKNOWN 不计失败次数。
    manual_close_max_retryable_failures: int = 5
    # 总时限自创建起算，等待开盘/会话/网络恢复也计入（用户决策）。
    manual_close_deadline_minutes: int = 30
    # 退避序列（秒）：WAIT 与 RETRYABLE 分开，执行器加 ±20% 抖动（F10-B）。
    manual_close_wait_backoff_seconds: tuple[int, ...] = (2, 5, 10, 30, 60, 120, 300)
    manual_close_retry_backoff_seconds: tuple[int, ...] = (2, 4, 8, 16, 30, 60)
    # 任务租约/轮询/成交后即时快照节流（F10-B 使用）。
    manual_close_lease_seconds: int = 60
    manual_close_poll_seconds: int = 5
    manual_close_fill_snapshot_min_interval_seconds: float = 1.0


settings = Settings()
