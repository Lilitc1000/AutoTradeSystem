"""test-only TTS 行情登录探针：仅 md 登录，不下单/撤单，不碰 DB/Redis。

凭证只从 CTP_TTS_* 环境变量读取，任何日志都不打印密码值。
flow 目录固定写容器内 /tmp（仓库挂载为只读，避免误写仓库）。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

p = argparse.ArgumentParser()
p.add_argument("--flow-dir", default="/tmp/ctpflow/login")
args = p.parse_args()

BROKER = os.getenv("CTP_TTS_BROKER_ID", "") or "9999"
USER = os.getenv("CTP_TTS_USER_ID", "")
PASSWORD = os.getenv("CTP_TTS_PASSWORD", "")
FRONT = os.getenv("CTP_TTS_MD_FRONT", "") or "tcp://182.254.243.31:40011"

if not USER or not PASSWORD:
    print("[probe] BLOCKED(凭证): CTP_TTS_USER_ID / CTP_TTS_PASSWORD 为空（仅报变量名）")
    sys.exit(10)

os.makedirs(args.flow_dir, exist_ok=True)

from openctp_ctp.thostmduserapi import (  # noqa: E402 - 解析参数并准备 flow 目录后再导入 CTP API，导入不在文件顶部
    CThostFtdcMdApi,
    CThostFtdcMdSpi,
    CThostFtdcReqUserLoginField,
)

api = CThostFtdcMdApi.CreateFtdcMdApi(args.flow_dir + "/")


class Impl(CThostFtdcMdSpi):
    def __init__(self) -> None:
        super().__init__()
        self.done = False
        self.ok = False

    def OnFrontConnected(self) -> None:
        print("[probe] OnFrontConnected", flush=True)
        f = CThostFtdcReqUserLoginField()
        f.BrokerID = BROKER
        f.UserID = USER
        f.Password = PASSWORD
        api.ReqUserLogin(f, 1)

    def OnFrontDisconnected(self, reason: int) -> None:
        print(f"[probe] OnFrontDisconnected reason={reason}", flush=True)

    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, _request_id: int, _is_last: bool) -> None:
        self.done = True
        err_id = int(getattr(pRspInfo, "ErrorID", 0) or 0) if pRspInfo else 0
        err_msg = getattr(pRspInfo, "ErrorMsg", "") if pRspInfo else ""
        if err_id != 0:
            print(f"[probe] LOGIN FAIL ErrorID={err_id} ErrorMsg={err_msg!r}", flush=True)
            return
        self.ok = True
        r = pRspUserLogin
        print(
            "[probe] LOGIN OK "
            f"TradingDay={getattr(r, 'TradingDay', '?')} "
            f"FrontID={getattr(r, 'FrontID', '?')} "
            f"SessionID={getattr(r, 'SessionID', '?')} "
            f"MaxOrderRef={getattr(r, 'MaxOrderRef', '?')} "
            f"SystemName={getattr(r, 'SystemName', '?')!r} "
            f"BrokerID={getattr(r, 'BrokerID', '?')} "
            f"UserID={getattr(r, 'UserID', '?')}",
            flush=True,
        )


impl = Impl()
api.RegisterSpi(impl)
api.RegisterFront(FRONT)
print(f"[probe] BrokerID={BROKER} UserID={USER} Front={FRONT}", flush=True)
api.Init()
deadline = time.time() + 25
while time.time() < deadline and not impl.done:
    time.sleep(0.1)
api.Release()
if not impl.done:
    print("[probe] TIMEOUT 25s 内未收到登录响应", flush=True)
    sys.exit(1)
sys.exit(0 if impl.ok else 3)
