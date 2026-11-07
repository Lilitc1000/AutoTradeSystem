"""平仓诊断探针（B-009，test-only）：打印实际报单字段、回调来源与错误详情。

目标：让 TTS/CTP 平仓实验（1009 等）能看清“本地到底提交了什么”和
“柜台从哪个回调返回了什么”，不修平仓语义、不接生产 DB/Redis。

用法示例（凭证只从环境变量/.env 读取，脚本不打印任何密码）：
  # SimNow：买平空，限价远离市价（默认挂单不成交）；必须显式确认允许
  # 使用该 SimNow 会话——同 UserID 重复登录会踢掉运行中的 trade_gateway。
  python3 py_close_probe.py --account simnow --allow-simnow-session \\
      --contract rb2701 --direction long --offset close --price 2000

  # TTS：卖平多，显式补 ExchangeID，先开多 1 手再平（最小组合）
  python3 py_close_probe.py --account tts --contract rb2701 \\
      --direction short --offset close --exchange-id SHFE --open-first

方向/开平语义（与 CTP 一致，二者独立）：
  --direction long  = CTP Direction '0'（买）
  --direction short = CTP Direction '1'（卖）
  平多仓 = --direction short --offset close
  平空仓 = --direction long  --offset close
  --open-first 会先用相反方向开仓（short+close 时先买开持多仓），再发平仓单。

默认 --order-price-type 2（限价）且价格远离市价，避免意外成交；要验证成交
请自行给贴近市价的价格。脚本只做诊断，不判断业务 PASS/FAIL。

凭证通道：环境变量优先；未设置时从 .devcontainer/.env 补全（setdefault）。
  simnow: SIMNOW_USER_ID / SIMNOW_PASSWORD / CTP_BROKER_ID / SIMNOW_APP_ID /
          SIMNOW_AUTH_CODE / CTP_TRADE_FRONT
  tts:    CTP_TTS_USER_ID / CTP_TTS_PASSWORD / CTP_TTS_BROKER_ID /
          CTP_TTS_APP_ID / CTP_TTS_AUTH_CODE / CTP_TTS_TRADE_FRONT
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# 实际提交的报单字段（与 worker._ORDER_INPUT_FIELDS 对齐 + 探针自填字段）。
# 打印这些字段而非只打 OrderRef，才能定位“平仓字段是否真的发出去了”。
ORDER_REQUEST_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "ExchangeID",
    "BrokerID",
    "InvestorID",
    "UserID",
    "Direction",
    "CombOffsetFlag",
    "CombHedgeFlag",
    "OrderPriceType",
    "LimitPrice",
    "VolumeTotalOriginal",
    "TimeCondition",
    "VolumeCondition",
    "MinVolume",
    "ContingentCondition",
    "ForceCloseReason",
    "StopPrice",
    "IsAutoSuspend",
    "UserProductInfo",
    "IPAddress",
    "MacAddress",
)
ACTION_REQUEST_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "ExchangeID",
    "BrokerID",
    "InvestorID",
    "UserID",
    "FrontID",
    "SessionID",
    "OrderActionRef",
    "ActionFlag",
)
POSITION_FIELDS = (
    "InstrumentID",
    "ExchangeID",
    "PosiDirection",
    "Position",
    "YdPosition",
    "TodayPosition",
    "LongFrozen",
    "ShortFrozen",
    "PositionDate",
    "UseMargin",
)

# CTP 编码：Direction '0'=买 '1'=卖；Offset '0'=开 '1'=平 '3'=平今。
DIRECTION_CODE = {"long": "0", "short": "1"}
OFFSET_CODE = {
    "open": "0",
    "close": "1",
    "close_today": "3",
    "close_yesterday": "1",
}
OPPOSITE = {"long": "short", "short": "long"}

ACCOUNT_ENV = {
    "simnow": {
        "user": "SIMNOW_USER_ID",
        "password": "SIMNOW_PASSWORD",
        "broker": "CTP_BROKER_ID",
        "app_id": "SIMNOW_APP_ID",
        "auth_code": "SIMNOW_AUTH_CODE",
        "front": "CTP_TRADE_FRONT",
    },
    "tts": {
        "user": "CTP_TTS_USER_ID",
        "password": "CTP_TTS_PASSWORD",
        "broker": "CTP_TTS_BROKER_ID",
        "app_id": "CTP_TTS_APP_ID",
        "auth_code": "CTP_TTS_AUTH_CODE",
        "front": "CTP_TTS_TRADE_FRONT",
    },
}
ACCOUNT_DEFAULTS = {
    "simnow": {
        "broker": "9999",
        "app_id": "simnow_client_test",
        "auth_code": "0000000000000000",
        "front": "tcp://182.254.243.31:30001",
    },
    "tts": {"broker": "", "app_id": "", "auth_code": "", "front": ""},
}

# 仓库根：scripts/ctp_probe -> scripts -> backend -> 仓库根
_REPO_ROOT = str(Path(__file__).resolve().parents[3])


def _load_env(env_file: str | None) -> str | None:
    """环境变量缺凭证时从 .devcontainer/.env 补全（只 setdefault，不覆盖）。"""
    paths = (
        [env_file]
        if env_file
        else [
            "/workspace/.devcontainer/.env",  # 容器内
            "//wsl.localhost/Ubuntu/home/autotoll/repos/AutoTradeSystem/.devcontainer/.env",
            os.path.join(os.path.dirname(__file__), "..", "..", "..", ".devcontainer", ".env"),
        ]
    )
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())
        return path
    return None


def _local_ip() -> str:
    """本机出口 IP（看穿式报单字段 IPAddress 用）。"""
    import socket

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return str(ip)
    except OSError:
        return "127.0.0.1"


def _local_mac() -> str:
    """本机 MAC（看穿式报单字段 MacAddress 用）：Linux 读 sysfs，Windows 用 uuid.getnode。"""
    try:
        with open("/sys/class/net/eth0/address", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        import uuid

        node = uuid.getnode()
        return ":".join(f"{(node >> shift) & 0xFF:02x}" for shift in range(40, -1, -8))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CTP/TTS 平仓诊断探针（test-only）")
    parser.add_argument(
        "--account",
        choices=("simnow", "tts"),
        required=True,
        help="必填：选择凭证通道，避免默认登录 SimNow 踢掉生产 trade_gateway",
    )
    parser.add_argument("--contract", default="rb2701")
    parser.add_argument("--direction", choices=("long", "short"), default="long")
    parser.add_argument(
        "--offset",
        choices=("open", "close", "close_today", "close_yesterday"),
        default="close",
    )
    parser.add_argument("--exchange-id", default="", help="留空则不填（TTS 平仓常需显式补）")
    parser.add_argument("--hedge-flag", default="1", help="CombHedgeFlag，1=投机")
    parser.add_argument("--order-price-type", default="2", help="CTP: '2'=限价 '1'=任意价")
    parser.add_argument("--price", type=float, default=2950.0, help="默认远离市价，避免成交")
    parser.add_argument("--open-price", type=float, default=None, help="先开仓时的价格，默认同 --price")
    parser.add_argument("--volume", type=int, default=1)
    parser.add_argument("--repeat", type=int, default=1, help="平仓单重复次数")
    parser.add_argument("--wait", type=float, default=1.0, help="每笔单等待回调秒数")
    parser.add_argument("--open-first", action="store_true", help="先反向开仓，再发平仓单")
    parser.add_argument("--cancel", action="store_true", help="每笔单后尝试撤单")
    parser.add_argument("--front", default=None, help="覆盖交易前置地址")
    parser.add_argument(
        "--flow-dir",
        default=None,
        help="覆盖 CTP flow 目录（默认系统临时目录，运行前清空重建）",
    )
    parser.add_argument("--env-file", default=None, help="指定 .env 路径（默认真实项目路径）")
    parser.add_argument("--skip-position-query", action="store_true")
    parser.add_argument(
        "--allow-simnow-session",
        action="store_true",
        help="确认允许使用 SimNow 账号登录（同 UserID 会踢掉运行中的 trade_gateway）",
    )
    args = parser.parse_args(argv)

    if args.account == "simnow" and not args.allow_simnow_session:
        # 防误连生产：SimNow 同一 UserID 重复登录会互踢；探针默认拒绝，
        # 避免诊断动作把正在运行的 trade_gateway 挤下线。
        parser.error(
            "--account simnow 需要显式 --allow-simnow-session："
            "若该 UserID 正被 trade_gateway 使用，本次登录会踢掉生产会话；"
            "确认该账号仅用于探针后重试"
        )
    return args


def _reject_unsafe_flow_dir(path: str, raw: str) -> None:
    """拒绝可能被 rmtree 误删的危险 flow 目录（根/家目录/仓库根及其祖先）。"""
    if not raw.strip():
        raise SystemExit("拒绝空的 --flow-dir（默认临时目录请直接省略该参数）")
    # 根目录（'/'、'//'）与过浅路径：至少 /a/b 两级，避免清空 /home、/tmp 等。
    if len(Path(path).parts) < 3:
        raise SystemExit(f"拒绝过浅或根目录作为 flow 目录：{path}")
    protected_dirs = {
        os.path.realpath(os.path.expanduser("~")),
        _REPO_ROOT,
        os.path.realpath(os.getcwd()),
    }
    for protected in protected_dirs:
        # path 是敏感目录本身或其祖先，都可能一次 rmtree 清掉用户数据。
        if protected == path or protected.startswith(path + os.sep):
            raise SystemExit(f"拒绝清空危险目录作为 flow 目录：{path}")


def _prepare_flow_dir(flow_dir: str | None) -> tuple[str, bool]:
    """准备本次运行的 CTP flow 目录，返回 (realpath, 是否本次创建的临时目录)。

    崩溃/被杀残留的 flow/session 文件会让 CreateFtdcTraderApi/Init 挂起
    （实踩：无任何输出）——所以每次运行前必须 rmtree + mkdir。默认用
    tempfile.mkdtemp 而不是仓库相对路径，避免会话文件落进工作区。

    显式 --flow-dir 只接受 realpath 后深度 >=2 且非根/家目录/仓库根/cwd 及其
    祖先的路径，防止 rmtree 误删；空串同样拒绝（不能悄悄回落到临时目录）。
    """
    if flow_dir is not None:
        path = os.path.realpath(os.path.expanduser(flow_dir))
        _reject_unsafe_flow_dir(path, flow_dir)
        ephemeral = False
    else:
        path = os.path.realpath(tempfile.mkdtemp(prefix="ats-close-probe-flow-"))
        ephemeral = True
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path, ephemeral


def _cleanup_flow_dir(path: str, ephemeral: bool) -> None:
    """退出时只清理本次创建的临时 flow 目录，不删用户显式指定目录。"""
    if ephemeral:
        shutil.rmtree(path, ignore_errors=True)


def _env_value(account: str, key: str) -> str:
    env_key = ACCOUNT_ENV[account][key]
    value = os.getenv(env_key, "")
    if not value:
        value = ACCOUNT_DEFAULTS[account][key]
    return value


def _require_env(account: str, key: str) -> str:
    value = _env_value(account, key)
    if not value:
        raise SystemExit(f"缺少环境变量 {ACCOUNT_ENV[account][key]}")
    return value


def _field_snapshot(field: Any, names: tuple[str, ...]) -> dict[str, Any]:
    """读取 SWIG field 的实际值（缺失属性跳过，不臆造）。"""
    snapshot: dict[str, Any] = {}
    if field is None:
        return snapshot
    for name in names:
        value = getattr(field, name, None)
        if value is not None:
            snapshot[name] = value
    return snapshot


def _print_field_snapshot(label: str, snapshot: dict[str, Any]) -> None:
    print(f"[close-probe] {label}（{len(snapshot)} 字段）:", flush=True)
    for key, value in snapshot.items():
        if isinstance(value, str):
            print(f"  {key} = {value!r} (len={len(value)})", flush=True)
        else:
            print(f"  {key} = {value!r}", flush=True)


def _print_rsp(source: str, request_id: int, pRspInfo: Any) -> None:
    if pRspInfo is None:
        print(f"[close-probe] {source} req={request_id} rsp=None", flush=True)
        return
    error_id = getattr(pRspInfo, "ErrorID", None)
    error_msg = getattr(pRspInfo, "ErrorMsg", "") or ""
    print(
        f"[close-probe] {source} req={request_id} ErrorID={error_id!r} "
        f"ErrorMsg={error_msg!r} len={len(str(error_msg))}",
        flush=True,
    )


def _assign(field: Any, values: dict[str, Any]) -> None:
    """只写 field 真实存在的属性（不同 CTP/TTS 版本字段集合可能略有差异）。"""
    for key, value in values.items():
        if hasattr(field, key):
            setattr(field, key, value)


def _wait(predicate: Callable[[], bool], timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def main() -> int:
    args = _parse_args()
    loaded = _load_env(args.env_file)
    if loaded:
        print(f"[close-probe] 凭证文件：{loaded}（值不打印）", flush=True)

    account = args.account
    user = _require_env(account, "user")
    password = _require_env(account, "password")
    broker = _env_value(account, "broker")
    app_id = _env_value(account, "app_id")
    auth_code = _env_value(account, "auth_code")
    front = args.front or _env_value(account, "front")
    if not front:
        raise SystemExit(f"缺少交易前置：请设置 {ACCOUNT_ENV[account]['front']} 或 --front")
    # 只打印 UserID / front（非敏感），让操作者确认没有连错账号/环境。
    print(f"[close-probe] 账号={account} UserID={user} front={front}", flush=True)

    if args.open_first and args.offset == "open":
        print("[close-probe] --open-first 需要 --offset 为平仓方向", flush=True)
        return 2
    if args.repeat < 1:
        print("[close-probe] --repeat 必须 >= 1", flush=True)
        return 2

    import gc

    gc.disable()  # openctp SWIG + GC segfault 规避（见 worker.py docstring）

    from openctp_ctp.thosttraderapi import (
        CThostFtdcInputOrderActionField,
        CThostFtdcInputOrderField,
        CThostFtdcQryInvestorPositionField,
        CThostFtdcReqAuthenticateField,
        CThostFtdcReqUserLoginField,
        CThostFtdcSettlementInfoConfirmField,
        CThostFtdcTraderApi,
        CThostFtdcTraderSpi,
    )

    flow_dir, ephemeral_flow_dir = _prepare_flow_dir(args.flow_dir)
    print(f"[close-probe] flow 目录：{flow_dir}（已清空重建）", flush=True)

    api: Any = None
    lock = threading.Lock()
    state: dict[str, Any] = {
        "login": False,
        "settled": False,
        "front_id": 0,
        "session_id": 0,
        "req_id": 0,
        "position_done": False,
        "callback_seq": 0,
        "last_callback": "",
        "errors": [],
        "order_refs": [],
        "order_seq": 0,
        "traded": False,
    }

    try:
        api = CThostFtdcTraderApi.CreateFtdcTraderApi(flow_dir)

        # SWIG field 全部预创建（回调线程内构造对象会 segfault，见 worker 约束 2）
        auth_field = CThostFtdcReqAuthenticateField()
        login_field = CThostFtdcReqUserLoginField()
        confirm_field = CThostFtdcSettlementInfoConfirmField()
        order_field = CThostFtdcInputOrderField()
        action_field = CThostFtdcInputOrderActionField()
        pos_field = CThostFtdcQryInvestorPositionField()

        def _next_request_id() -> int:
            with lock:
                state["req_id"] += 1
                return int(state["req_id"])

        def _mark_callback(source: str) -> None:
            with lock:
                state["callback_seq"] += 1
                state["last_callback"] = source

        class Impl(CThostFtdcTraderSpi):
            def OnFrontConnected(self) -> None:
                print(f"[close-probe] 前置连接成功 {front}", flush=True)
                auth = auth_field
                auth.BrokerID = broker
                auth.UserID = user
                auth.AppID = app_id
                auth.AuthCode = auth_code
                api.ReqAuthenticate(auth, _next_request_id())

            def OnRspAuthenticate(
                self, _pRspAuthenticateField: Any, pRspInfo: Any, nRequestID: int, _bIsLast: bool
            ) -> None:
                _print_rsp("OnRspAuthenticate", nRequestID, pRspInfo)
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                login = login_field
                login.BrokerID = broker
                login.UserID = user
                login.Password = password
                api.ReqUserLogin(login, _next_request_id())

            def OnRspUserLogin(self, pRspUserLogin: Any, pRspInfo: Any, nRequestID: int, _bIsLast: bool) -> None:
                _print_rsp("OnRspUserLogin", nRequestID, pRspInfo)
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                with lock:
                    state["login"] = True
                    state["front_id"] = int(getattr(pRspUserLogin, "FrontID", 0) or 0)
                    state["session_id"] = int(getattr(pRspUserLogin, "SessionID", 0) or 0)
                print(
                    f"[close-probe] 登录成功 TradingDay={getattr(pRspUserLogin, 'TradingDay', '?')} "
                    f"FrontID={state['front_id']} SessionID={state['session_id']}",
                    flush=True,
                )
                confirm = confirm_field
                confirm.BrokerID = broker
                confirm.InvestorID = user
                api.ReqSettlementInfoConfirm(confirm, _next_request_id())

            def OnRspSettlementInfoConfirm(
                self, _pSettlementInfoConfirm: Any, pRspInfo: Any, nRequestID: int, _bIsLast: bool
            ) -> None:
                _print_rsp("OnRspSettlementInfoConfirm", nRequestID, pRspInfo)
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                with lock:
                    state["settled"] = True
                print("[close-probe] 结算单已确认", flush=True)

            def OnRspQryInvestorPosition(
                self, pInvestorPosition: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool
            ) -> None:
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    _print_rsp("OnRspQryInvestorPosition", nRequestID, pRspInfo)
                elif pInvestorPosition is not None:
                    _print_field_snapshot(
                        f"持仓 req={nRequestID}",
                        _field_snapshot(pInvestorPosition, POSITION_FIELDS),
                    )
                if bIsLast:
                    with lock:
                        state["position_done"] = True
                    print("[close-probe] 持仓查询完成", flush=True)

            def OnRspOrderInsert(self, pInputOrder: Any, pRspInfo: Any, nRequestID: int, _bIsLast: bool) -> None:
                _print_rsp("OnRspOrderInsert", nRequestID, pRspInfo)
                _print_field_snapshot("OnRspOrderInsert 回报字段", _field_snapshot(pInputOrder, ORDER_REQUEST_FIELDS))
                with lock:
                    state["errors"].append(
                        {
                            "source": "OnRspOrderInsert",
                            "request_id": nRequestID,
                            "error_id": getattr(pRspInfo, "ErrorID", None),
                            "error_msg": getattr(pRspInfo, "ErrorMsg", ""),
                            "order_ref": getattr(pInputOrder, "OrderRef", ""),
                        }
                    )
                _mark_callback("OnRspOrderInsert")

            def OnErrRtnOrderInsert(self, pInputOrder: Any, pRspInfo: Any) -> None:
                _print_rsp("OnErrRtnOrderInsert", 0, pRspInfo)
                _print_field_snapshot(
                    "OnErrRtnOrderInsert 回报字段",
                    _field_snapshot(pInputOrder, ORDER_REQUEST_FIELDS),
                )
                with lock:
                    state["errors"].append(
                        {
                            "source": "OnErrRtnOrderInsert",
                            "request_id": 0,
                            "error_id": getattr(pRspInfo, "ErrorID", None),
                            "error_msg": getattr(pRspInfo, "ErrorMsg", ""),
                            "order_ref": getattr(pInputOrder, "OrderRef", ""),
                        }
                    )
                _mark_callback("OnErrRtnOrderInsert")

            def OnRspOrderAction(self, pInputOrderAction: Any, pRspInfo: Any, nRequestID: int, _bIsLast: bool) -> None:
                _print_rsp("OnRspOrderAction", nRequestID, pRspInfo)
                _print_field_snapshot("撤单回报字段", _field_snapshot(pInputOrderAction, ACTION_REQUEST_FIELDS))
                _mark_callback("OnRspOrderAction")

            def OnErrRtnOrderAction(self, pOrderAction: Any, pRspInfo: Any) -> None:
                _print_rsp("OnErrRtnOrderAction", 0, pRspInfo)
                _print_field_snapshot("撤单错误字段", _field_snapshot(pOrderAction, ACTION_REQUEST_FIELDS))
                _mark_callback("OnErrRtnOrderAction")

            def OnRspError(self, pRspInfo: Any, nRequestID: int, _bIsLast: bool) -> None:
                _print_rsp("OnRspError", nRequestID, pRspInfo)
                with lock:
                    state["errors"].append(
                        {
                            "source": "OnRspError",
                            "request_id": nRequestID,
                            "error_id": getattr(pRspInfo, "ErrorID", None),
                            "error_msg": getattr(pRspInfo, "ErrorMsg", ""),
                            "order_ref": "",
                        }
                    )
                _mark_callback("OnRspError")

            def OnRtnOrder(self, pOrder: Any) -> None:
                status = getattr(pOrder, "OrderStatus", None)
                submit_status = getattr(pOrder, "OrderSubmitStatus", None)
                raw_msg = getattr(pOrder, "StatusMsg", "") or ""
                print(
                    f"[close-probe] OnRtnOrder OrderRef={getattr(pOrder, 'OrderRef', '')!r} "
                    f"OrderStatus={status!r} OrderSubmitStatus={submit_status!r} "
                    f"StatusMsg={raw_msg!r} len={len(str(raw_msg))}",
                    flush=True,
                )
                _mark_callback("OnRtnOrder")

            def OnRtnTrade(self, pTrade: Any) -> None:
                with lock:
                    state["traded"] = True
                print(
                    f"[close-probe] OnRtnTrade OrderRef={getattr(pTrade, 'OrderRef', '')!r} "
                    f"TradeID={getattr(pTrade, 'TradeID', '')!r} "
                    f"Volume={getattr(pTrade, 'Volume', None)!r} "
                    f"Price={getattr(pTrade, 'Price', None)!r}",
                    flush=True,
                )
                _mark_callback("OnRtnTrade")

        # spi 必须持引用（inline 实例会被 GC，SWIG director 回调到已毁对象）
        spi = Impl()
        api.RegisterSpi(spi)
        api.RegisterFront(front)
        api.SubscribePrivateTopic(2)
        api.SubscribePublicTopic(2)
        api.Init()

        if not _wait(lambda: bool(state["settled"]), 15):
            print("[close-probe] 登录/结算确认超时", flush=True)
            return 1

        if not args.skip_position_query:
            pos = pos_field
            pos.BrokerID = broker
            pos.InvestorID = user
            pos.InstrumentID = args.contract
            with lock:
                state["position_done"] = False
            api.ReqQryInvestorPosition(pos, _next_request_id())
            _wait(lambda: bool(state["position_done"]), 3.0)

        def _submit(direction: str, offset: str, price: float, label: str) -> str:
            with lock:
                state["order_seq"] = int(state["order_seq"]) + 1
                ref = f"{os.getpid() % 1000:03d}{int(time.time() * 1000) % 1_000_000:06d}{int(state['order_seq']):02d}"
                state["order_refs"].append(ref)
            request_id = _next_request_id()
            values: dict[str, Any] = {
                "BrokerID": broker,
                "InvestorID": user,
                "UserID": user,
                "InstrumentID": args.contract,
                "ExchangeID": args.exchange_id,
                "OrderRef": ref,
                "Direction": DIRECTION_CODE[direction],
                "CombOffsetFlag": OFFSET_CODE[offset],
                "CombHedgeFlag": args.hedge_flag,
                "OrderPriceType": args.order_price_type,
                "LimitPrice": price,
                "VolumeTotalOriginal": args.volume,
                "TimeCondition": "3",
                "VolumeCondition": "1",
                "MinVolume": 1,
                "ContingentCondition": "1",
                "StopPrice": 0.0,
                "ForceCloseReason": "0",
                "IsAutoSuspend": 0,
                "UserProductInfo": "ats_close_probe",
                "IPAddress": _local_ip(),
                "MacAddress": _local_mac(),
            }
            _assign(order_field, values)
            print(
                f"[close-probe] {label} 发单 RequestID={request_id} "
                f"direction={direction}({DIRECTION_CODE[direction]}) "
                f"offset={offset}({OFFSET_CODE[offset]})",
                flush=True,
            )
            snapshot = _field_snapshot(order_field, ORDER_REQUEST_FIELDS)
            snapshot["RequestID(api)"] = request_id
            _print_field_snapshot(f"{label} 实际请求", snapshot)

            with lock:
                before = int(state["callback_seq"])
            api.ReqOrderInsert(order_field, request_id)
            if not _wait(lambda: int(state["callback_seq"]) > before, args.wait):
                print(
                    f"[close-probe] {label} OrderRef={ref} 在 {args.wait}s 内无报单回调",
                    flush=True,
                )
            return ref

        def _cancel(ref: str) -> None:
            request_id = _next_request_id()
            _assign(
                action_field,
                {
                    "BrokerID": broker,
                    "InvestorID": user,
                    "UserID": user,
                    "InstrumentID": args.contract,
                    "ExchangeID": args.exchange_id,
                    "OrderRef": ref,
                    "FrontID": state["front_id"],
                    "SessionID": state["session_id"],
                    "ActionFlag": "0",
                },
            )
            print(f"[close-probe] 撤单 RequestID={request_id} OrderRef={ref}", flush=True)
            with lock:
                before = int(state["callback_seq"])
            api.ReqOrderAction(action_field, request_id)
            if not _wait(lambda: int(state["callback_seq"]) > before, min(args.wait, 1.0)):
                print(f"[close-probe] 撤单 OrderRef={ref} 在 {args.wait}s 内无回调", flush=True)

        if args.open_first:
            open_direction = OPPOSITE[args.direction]
            open_price = args.open_price if args.open_price is not None else args.price
            opened_ref = _submit(
                open_direction,
                "open",
                open_price,
                f"先开仓({open_direction})",
            )
            if not _wait(lambda: bool(state["traded"]), args.wait):
                print(
                    "[close-probe] 开仓单等待期内未成交（默认远离市价，属预期；要建仓请用 --open-price 贴近市价）",
                    flush=True,
                )
            if args.cancel:
                _cancel(opened_ref)

        for index in range(1, args.repeat + 1):
            ref = _submit(
                args.direction,
                args.offset,
                args.price,
                f"平仓第{index}/{args.repeat}单",
            )
            if args.cancel:
                _cancel(ref)
    finally:
        if api is not None:
            print(
                f"[close-probe] 汇总 OrderRefs={state['order_refs']!r} "
                f"last_callback={state['last_callback']!r} errors={state['errors']!r}",
                flush=True,
            )
            api.Release()
        _cleanup_flow_dir(flow_dir, ephemeral_flow_dir)

    return 0


if __name__ == "__main__":
    sys.exit(main())
