"""CTP 连接配置（账号/窗口/字段校验），不含任何 worker 或会话状态。"""

from __future__ import annotations

from ....common.account_ports import ActiveAccountCredentialPort
from ....common.settings import settings
from .ctp_adapter_types import logger
from .ctp_session_profile import ctp_session_profile_or_default
from .field_limits import validate_ctp_config


class CtpConfig:
    """CTP 连接配置（默认从 settings 读，SimNow 凭证走 .env）。"""

    def __init__(
        self,
        broker_id: str = "9999",
        user_id: str = "",
        password: str = "",
        app_id: str = "simnow_client_test",
        auth_code: str = "0000000000000000",
        md_front: str = "tcp://182.254.243.31:40011",
        trade_front: str = "tcp://182.254.243.31:40001",
        flow_dir: str = "/tmp/futures_ctp",
        account_id: int | None = None,
        ctp_session_profile: str = "STANDARD",
    ) -> None:
        """flow_dir：CTP 流文件目录（必须本地可写；容器 /workspace 是 9p 挂载，
        CTP 在其上创建 CFlow 文件会失败，故默认放 /tmp）。

        account_id：行情写端必须带账号上下文，用于生成
        ``md:ctp:last:{account_id}:{contract}``。来自 .env 的全局配置没有
        账号归属（None），行情适配器据此拒绝写快照（fail-closed），
        不得用 0/None 冒充账号。

        ctp_session_profile：账号级 CTP 服务窗口（STANDARD /
        SIMNOW_7X24），由 active account 行读取，行情与交易共用；未知值
        回落 STANDARD。
        """
        self.broker_id = broker_id
        self.user_id = user_id
        self.password = password
        self.app_id = app_id
        self.auth_code = auth_code
        self.md_front = md_front
        self.trade_front = trade_front
        self.flow_dir = flow_dir
        self.account_id = account_id
        self.ctp_session_profile = ctp_session_profile_or_default(ctp_session_profile).value
        # F-115：构造期不做统一校验——同一份配置可能只用于 md（行情登录
        # 不写 AppID/AuthCode），统一校验会让 md_gateway 因无关字段误杀。
        # 由 _start_worker / run_ctp_worker 按实际路径（mode）校验。

    def validate(self, mode: str = "td") -> None:
        """按使用路径校验字段长度；超长抛 ``ValidationError``（F-115）。"""
        validate_ctp_config(self, mode=mode)

    def flow_path(self, name: str) -> str:
        """确保 flow 子目录存在并返回（CTP CreateFtdcXxxApi 入参）。"""
        import os  # noqa: PLC0415 - flow 路径为可选功能，在方法内导入 os 保持局部性

        path = os.path.join(self.flow_dir, name)
        os.makedirs(path, exist_ok=True)
        return path

    @classmethod
    def from_settings(cls) -> CtpConfig:
        return cls(
            broker_id=settings.ctp_broker_id,
            user_id=settings.simnow_user_id,
            password=settings.simnow_password,
            app_id=settings.simnow_app_id,
            auth_code=settings.simnow_auth_code,
            md_front=settings.ctp_md_front,
            trade_front=settings.ctp_trade_front,
        )

    @classmethod
    async def from_active_account(
        cls,
        owner_id: int | None = None,
        *,
        credentials: ActiveAccountCredentialPort | None = None,
    ) -> CtpConfig | None:
        """激活交易账号（经 kernel 凭证端口）→ CtpConfig（含 account_id）。

        行情写端必须按账号隔离 Redis key，因此不再回落 .env
        （全局配置没有账号归属，无法生成合法 CTP 快照键）。无端口、无 active
        账号、DB/解密失败或 account_id 非法时一律返回 None（fail-closed）。
        owner_id 传入时只取该用户的激活账号（M4-F-3）。

        本适配层不再 import ``AccountService``；凭证端口由组合根
        注入（实现负责解密）。本方法日志只记录 account_id 与失败类型，绝不
        打印密码/AuthCode 或异常原文。
        """
        if credentials is None:
            logger.error("未注入激活账号凭证端口，行情配置不可用（fail-closed）")
            return None
        try:
            items = list(await credentials.active_credentials())
        except Exception as exc:  # noqa: BLE001 - DB/解密失败必须 fail-closed
            logger.error("读取激活交易账号失败（%s），行情配置不可用", type(exc).__name__)
            return None
        if owner_id is not None:
            items = [item for item in items if item.owner_id == owner_id]
        if not items:
            logger.error("无激活交易账号，行情配置不可用（fail-closed）")
            return None
        item = items[0]
        raw_account_id = item.account_id
        if isinstance(raw_account_id, bool) or raw_account_id is None:
            logger.error("激活交易账号缺少合法 account_id，行情配置不可用（fail-closed）")
            return None
        try:
            account_id = int(raw_account_id)
        except (TypeError, ValueError):
            logger.error("激活交易账号 account_id 非法，行情配置不可用（fail-closed）")
            return None
        if account_id <= 0:
            logger.error("激活交易账号 account_id 非法，行情配置不可用（fail-closed）")
            return None
        if len(items) > 1:
            logger.warning(
                "存在 %d 个激活交易账号，本批行情会话仍为单账号，使用 account_id=%s",
                len(items),
                account_id,
            )
        return cls(
            broker_id=item.broker_id or "",
            user_id=item.user_id or "",
            password=item.password or "",
            app_id=item.app_id or "",
            auth_code=item.auth_code or "",
            md_front=item.md_front or "",
            trade_front=item.trade_front or "",
            account_id=account_id,
            ctp_session_profile=item.ctp_session_profile or "STANDARD",
        )
