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

from pydantic import model_validator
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

    # 策略 dry-run validation 进程（设计 §6.2）：
    # API 只持 ``VALIDATION_REDIS_URL``（validation ACL 用户），为空即 fail-closed
    # （STRATEGY_DRY_RUN_UNAVAILABLE）；严禁回退到 API 本地执行用户代码。
    # worker 使用 ``REDIS_URL``（同一 validation 用户），两套变量互不复用避免漂移。
    validation_redis_url: str = ""
    validation_request_ttl_seconds: int = 60
    validation_response_ttl_seconds: int = 90
    # 队列/并发上限（INV-B2-22）：队列满不无限入队，worker 全局并发默认 2。
    validation_max_queue: int = 16
    validation_concurrency: int = 2
    # API 等待与 worker 执行总预算；worker 另受单事件超时约束。
    validation_wait_timeout_seconds: float = 20.0
    validation_total_timeout_seconds: float = 20.0
    validation_event_timeout_seconds: float = 5.0
    validation_poll_interval_seconds: float = 0.05
    # 队列满时短暂等待后仍满即 429，避免把请求无限挂起。
    validation_busy_wait_seconds: float = 1.0
    # 请求/响应 JSON 大小上限（源码另受 strategy_dry_run 的 256KiB 约束）。
    validation_max_request_bytes: int = 512 * 1024
    validation_max_response_bytes: int = 512 * 1024

    # 回测参数扫描跨进程投递（S8b）：API 只投递/等待，扫描只在具备 bwrap 的
    # backtest_worker 内执行；复用 REDIS_URL/前缀，不新增 ACL 用户。
    # 等待预算须大于执行预算，执行超时由 worker 终止沙箱子进程并写错误响应。
    backtest_scan_request_ttl_seconds: int = 1200
    backtest_scan_response_ttl_seconds: int = 300
    backtest_scan_max_queue: int = 8
    backtest_scan_wait_timeout_seconds: float = 330.0
    backtest_scan_exec_timeout_seconds: float = 300.0
    backtest_scan_poll_interval_seconds: float = 0.2
    backtest_scan_busy_wait_seconds: float = 1.0
    # 回测队列非空时扫描让出槽位的轮询间隔（回测优先，避免忙等）。
    backtest_scan_yield_interval_seconds: float = 0.5
    # 优雅退出：SIGTERM 后等待在途扫描自行终止的上限。
    backtest_scan_shutdown_grace_seconds: float = 10.0
    backtest_scan_max_request_bytes: int = 1024 * 1024
    backtest_scan_max_response_bytes: int = 2 * 1024 * 1024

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

    # CTP 行情动态订阅/退订（docs/features/inventory.md §8.8）。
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

    # LIVE next_open 能力门禁（tick 压测结论）。
    # 2026-11-24 用户决定：实盘不是安全禁用项，默认即允许 LIVE；
    # tick 压测已 PASS。显式空/FAIL 仍阻断（EXECUTION_CAPABILITY_UNAVAILABLE），
    # 保留为运维 kill switch，不得用 bar 收盘降级冒充。
    live_execution_capability: str = "PASS"

    # 秒级 1m forming（ATS_TICK_FORMING）：tq_stream 用 TQ quote 变化喂
    # BarAggregator，每秒发布 md.bar.{symbol} 的 1m forming（final=false）。
    # 默认关闭＝回退到旧逻辑（forming 走 TQ kline、30s 周期）；开启后 1m final
    # 仍以 TQ kline 为准，forming 只做展示、不落盘。
    ats_tick_forming: bool = False

    # F-10 人工平仓异步任务（契约与执行器分属不同模块）。
    # 同一任务真实失败（RETRYABLE）上限；WAIT/UNKNOWN 不计失败次数。
    manual_close_max_retryable_failures: int = 5
    # 总时限自创建起算，等待开盘/会话/网络恢复也计入（用户决策）。
    manual_close_deadline_minutes: int = 30
    # 退避序列（秒）：WAIT 与 RETRYABLE 分开，执行器加 ±20% 抖动。
    manual_close_wait_backoff_seconds: tuple[int, ...] = (2, 5, 10, 30, 60, 120, 300)
    manual_close_retry_backoff_seconds: tuple[int, ...] = (2, 4, 8, 16, 30, 60)
    # 任务租约/轮询/成交后即时快照节流（执行器使用）。
    manual_close_lease_seconds: int = 60
    manual_close_poll_seconds: int = 5
    manual_close_fill_snapshot_min_interval_seconds: float = 1.0

    # 交易指令 DB outbox（docs/agents/order-outbox-design.md §10.2）。
    # 硬切后不再有总开关/分层开关：手动单、策略单、撤单、amend 一律
    # 同事务写 outbox，由 trade_gateway dispatcher 投递。以下只保留运行参数。
    outbox_poll_seconds: float = 1.0
    outbox_batch_size: int = 20
    outbox_lease_seconds: int = 30
    # ACK 超时必须大于执行器最坏耗时：MARKET 追单最多 4 轮 ×（3s 等待 +
    # 2s 撤单确认）≈ 20s，30s 留 1.5 倍余量。过小会在执行期间把行退回
    # PENDING 重发，并让仍在占位的订单被误判孤儿。
    outbox_ack_timeout_seconds: int = 30
    outbox_max_attempts: int = 20
    outbox_max_age_seconds: int = 300
    outbox_retention_days: int = 30
    # 手工重放/手工指令的默认有效期（秒）。
    outbox_manual_ttl_seconds: int = 60
    # 策略指令有效期（秒），从生成时刻起算；迟到 bar 立即过期（设计 §22.7）。
    outbox_strategy_ttl_seconds: int = 60
    # 撤单指令有效期（秒）：撤单按 order_id 精确，迟到撤单不会误撤新单，
    # 长 TTL 只为清理陈旧意图（设计 §23.3）。
    outbox_cancel_ttl_seconds: int = 3600
    # 撤单最大年龄（DEAD 判据），必须 ≤ outbox_cancel_ttl_seconds；不能沿用
    # ORDER 的 300s，否则 gateway 离线 5 分钟就把合法撤单判 DEAD（§23.6）。
    outbox_cancel_max_age_seconds: int = 1800

    # ---- 结算单自动拉取（docs/agents/settlement-fetch-design.md §5）----
    # 单实例 fetcher + DB 租约队列；默认并发 1，避免多账号同时登录 CTP 互踢。
    settlement_fetch_max_concurrency: int = 1
    # 同一进程两次 CTP 会话建立的最小间隔（秒）；配合入队错峰覆盖 30+ 账号。
    settlement_fetch_session_interval_seconds: float = 20.0
    # 每账号每日会话尝试上限（claim 时递增）。
    settlement_fetch_max_attempts: int = 6
    # 短会话 worker 存活上限（秒）与租约（必须大于会话上限 + 收尾余量）。
    settlement_fetch_session_lifetime_seconds: int = 90
    settlement_fetch_lease_seconds: int = 120
    # 收到 SIGTERM 后等待当前 job 的上限（秒）；超时由 lease 过期回收。
    settlement_fetch_shutdown_grace_seconds: int = 90
    # 启动/重启补拉的最近交易日数（默认 3；历史不回填）。
    settlement_fetch_backfill_days: int = 3
    # 主窗口与次日补拉窗口（CST 本地时间，`HH:MM-HH:MM`）。
    # 全局窗口只是外层信封：主 18:30–23:00 覆盖 STANDARD 20:55–23:00；
    # 补拉 08:00–09:30 覆盖 STANDARD 08:55–09:20 与 DAY_ONLY 09:00–09:30。
    # job 自己的 next_attempt_at/window_deadline 才是精确账号窗口。
    settlement_fetch_window: str = "18:30-23:00"
    settlement_fetch_backfill_window: str = "08:00-09:30"
    # 重试退避序列（秒）：attempts=1 使用第一项；上限取最后一项。
    settlement_fetch_retry_backoff_seconds: tuple[int, ...] = (
        60,
        120,
        300,
        600,
        900,
        1800,
    )
    # G 通道等待网关结果的总超时；网关心跳缺失则直接 GATEWAY_UNAVAILABLE。
    settlement_fetch_gateway_timeout_seconds: float = 15.0
    # claim 轮询 / G 通道结果轮询间隔。
    settlement_fetch_poll_seconds: float = 5.0
    # 登录补拉每次最多入队的本人账号数（不 spawn 进程、不改登录时延）。
    settlement_fetch_login_max_accounts: int = 10

    @model_validator(mode="after")
    def _validate_outbox_bounds(self) -> Settings:
        """outbox 运行参数下限（配置错误必须启动即失败，不静默退化）。

        这些值直接参与投递/过期/重试判定：0 或负数会导致“永不投递”“重试
        次数为负”“last_published_at + timeout 回退到过去”等隐性故障，因此
        在 Settings 构造期 fail-closed。撤单最大年龄不得超过 TTL，否则合法
        撤单可能在 TTL 内就被判 DEAD（§23.6）。
        """
        if self.outbox_poll_seconds <= 0:
            raise ValueError("outbox_poll_seconds 必须 > 0")
        for field in (
            "outbox_batch_size",
            "outbox_lease_seconds",
            "outbox_ack_timeout_seconds",
            "outbox_max_attempts",
            "outbox_max_age_seconds",
            "outbox_retention_days",
            "outbox_manual_ttl_seconds",
            "outbox_strategy_ttl_seconds",
            "outbox_cancel_ttl_seconds",
            "outbox_cancel_max_age_seconds",
        ):
            if int(getattr(self, field)) < 1:
                raise ValueError(f"{field} 必须 >= 1")
        if self.outbox_cancel_max_age_seconds > self.outbox_cancel_ttl_seconds:
            raise ValueError(
                "outbox_cancel_max_age_seconds 必须 <= outbox_cancel_ttl_seconds"
            )
        return self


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
