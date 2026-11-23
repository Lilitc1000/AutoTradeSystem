"""应用配置（pydantic-settings）。

优先级：进程环境变量 > .env 文件 > 默认值。
.env 定位：优先仓库根的 .devcontainer/.env（按本文件位置回溯，与 cwd 无关——
进程从任何目录启动都能加载到）；开发环境密钥由 ensure_env.py 生成。
绝不回落到硬编码生产值。
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# 行情 bar 落盘开关（全周期，不是只落 1m）。
PERSIST_BARS_ENV = "ATS_PERSIST_BARS"
# 兼容旧名：历史变量名 ``ATS_PERSIST_MIN1`` 实际控制的是全周期落盘，容易误读为
# “只落 1m”。新变量优先、旧变量回退，等部署窗口统一改环境后删除旧分支。
LEGACY_PERSIST_MIN1_ENV = "ATS_PERSIST_MIN1"
_PERSIST_FALSE_VALUES = {"0", "false", "no", "off"}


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

    # F80-C1：CTP 行情动态订阅/退订（docs/features/inventory.md §8.8）。
    # 引用归零后先宽限保留，期间重新引用则取消退订；保护单/持仓来源不计入宽限例外——
    # 它们本身就让引用非空（硬保留）。
    md_ctp_unsub_grace_seconds: int = 300
    # 订阅成功后等待该合约首 tick 的探测窗口；超时按交易时段区分 no_tick / market_closed。
    md_ctp_first_tick_timeout_seconds: int = 15
    # MANUAL_VIEW 短租时长：到期未续租即视为不再需要该合约。
    md_ctp_manual_view_ttl_seconds: int = 60
    # 持久来源（持仓/策略/保护单/未完成委托）的周期重扫间隔。
    md_ctp_sync_interval_seconds: int = 15
    # 能力探测结果缓存（Redis）TTL；状态键本身无 TTL、显式维护。
    md_ctp_capability_ttl_seconds: int = 3600
    # 冷启动/排障用初始订阅合约（逗号分隔）。生产默认空：只按实际需求动态订阅。
    md_ctp_bootstrap_contracts: str = ""
    # CTP-B：canonical 仲裁在收盘后等待 CTP final 的宽限（秒）。CTP 未到才
    # 回退 TQ；day 同口径，仍受 D-82-3 ≤30s 预算约束。
    ctp_bar_grace_seconds: float = 5.0
    # W-MA-C/Q6：md_gateway 多账号会话上限（active ∪ retained）。超限时不建新
    # 会话、不关旧会话，切换预检 blocked_reason=MD_CAPACITY（fail-closed）。
    md_max_accounts: int = 4

    # 账户估算初始资金（P1：本地估算口径的起点；ATS_INITIAL_CAPITAL 可覆盖）
    initial_capital: Decimal = Decimal("1000000")

    # B8-C4/D-B8-01：LIVE next_open 能力门禁（tick 压测结论）。只有显式
    # ``PASS`` 才允许 LIVE 实例启动；空/其它值一律 fail-closed
    # （EXECUTION_CAPABILITY_UNAVAILABLE），不得用 bar 收盘降级冒充。
    live_execution_capability: str = ""

    # 秒级 1m forming（ATS_TICK_FORMING）：tq_stream 用 TQ quote 变化喂
    # BarAggregator，每秒发布 md.bar.{symbol} 的 1m forming（final=false）。
    # 默认关闭＝回退到旧逻辑（forming 走 TQ kline、30s 周期）；开启后 1m final
    # 仍以 TQ kline 为准，forming 只做展示、不落盘。
    ats_tick_forming: bool = False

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
    # O4-C：旧同步 CLOSE 分支退役开关（docs/agents/order-outbox-design.md §25）。
    # true（默认）＝保持现状：POST /api/trading/orders 的 CLOSE/CLOSE_TODAY/
    # CLOSE_YESTERDAY 走旧同步路径。false → 一律 409 LEGACY_CLOSE_DISABLED，
    # 不写 audit/outbox、不 publish，引导走 F-10 /api/trading/close-tasks。
    # 旧代码在 O4-D 前保留，可随时置 true 回滚。
    manual_close_sync_legacy_enabled: bool = True

    # 交易指令 DB outbox（docs/agents/order-outbox-design.md §10.2）。
    # 总开关默认关闭：O1-A 只建表/服务骨架，producer/dispatcher 接入在后续批次；
    # 关闭时必须保持现有直接 publish 行为不变。
    order_outbox_enabled: bool = False
    outbox_poll_seconds: float = 1.0
    outbox_batch_size: int = 20
    outbox_lease_seconds: int = 30
    # ACK 超时必须大于执行器最坏耗时：MARKET 追单最多 4 轮 ×（3s 等待 +
    # 2s 撤单确认）≈ 20s，30s 留 1.5 倍余量。过小会在执行期间把行退回
    # PENDING 重发，并让仍在占位的订单被误判孤儿（S2）。
    outbox_ack_timeout_seconds: int = 30
    outbox_max_attempts: int = 20
    outbox_max_age_seconds: int = 300
    outbox_retention_days: int = 30
    # 手工重放/手工指令的默认有效期（秒）。
    outbox_manual_ttl_seconds: int = 60
    # O2-A：策略单分层层开关。仅当 order_outbox_enabled=true 时生效；
    # true → 策略单在 _flush_live 同一事务写 order_outbox(source=STRATEGY)，
    # 提交后不再 direct publish；false → 旧 publish 路径（设计 §22.7）。
    outbox_strategy_enabled: bool = False
    # 策略指令有效期（秒），从生成时刻起算；迟到 bar 立即过期（设计 §22.7）。
    outbox_strategy_ttl_seconds: int = 60
    # O4-A：撤单 outbox 分层开关。仅当 order_outbox_enabled=true 时生效；
    # true → API/策略恢复撤单写 order_outbox(command_type=CANCEL) 且不直发；
    # false → 旧 bus.publish_order_cancel 路径逐字节不变（设计 §22.7/§23）。
    outbox_cancel_enabled: bool = False
    # 撤单指令有效期（秒）：撤单按 order_id 精确，迟到撤单不会误撤新单，
    # 长 TTL 只为清理陈旧意图（设计 §23.3）。
    outbox_cancel_ttl_seconds: int = 3600
    # 撤单最大年龄（DEAD 判据），必须 ≤ outbox_cancel_ttl_seconds；不能沿用
    # ORDER 的 300s，否则 gateway 离线 5 分钟就把合法撤单判 DEAD（§23.6）。
    outbox_cancel_max_age_seconds: int = 1800


settings = Settings()


def persist_bars_enabled(default: bool = False) -> bool:
    """行情 bar 是否写入 Parquet（全周期开关，tq_stream 与 min1 聚合层共用）。

    语义是“全周期 bar 落盘”：tq_stream 用它同时控制 1m 与
    3m/5m/15m/30m/60m/4h/day 的落盘；``BarAccumulator`` 用它控制 min1 聚合层。
    未设置时按调用方 ``default``（tq_stream 默认开启、min1 聚合层默认关闭，
    因为 SimNow 仿真价不能污染真实历史）。

    兼容旧变量 ``ATS_PERSIST_MIN1``：``ATS_PERSIST_BARS`` 优先，旧变量仅作回退；
    0/false/no/off 视为关闭。
    """
    raw = os.getenv(PERSIST_BARS_ENV)
    if raw is None or not raw.strip():
        raw = os.getenv(LEGACY_PERSIST_MIN1_ENV)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in _PERSIST_FALSE_VALUES
