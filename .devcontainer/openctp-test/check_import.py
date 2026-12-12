"""test-only 自检：import openctp_ctp + 确认加载的是 TTS 库（不连网络/不碰 DB/Redis）。

判定“是 TTS”的两种依据（任一成立）：
  1. 库二进制内含 openctp-tts 标记字符串；
  2. 库 md5 命中已知 TTS 6.7.11 哈希。
均不匹配则退出码 1，避免误把生产官方库当成 TTS 镜像使用。
"""
from __future__ import annotations

import glob
import hashlib
import os
import subprocess
import sys

SITE = os.environ.get("ATS_OPENCTP_SITE", "/usr/local/lib/python3.12/site-packages")
LIBDIR = os.path.join(SITE, "openctp_ctp.libs")

# TTS 6.7.11 已知哈希（仅用于校验，不用于任何连接逻辑）
KNOWN_TTS_MD5 = {
    "58d8ae9f00a6d2c37232d6bf65c5b214",  # thosttraderapi_se
    "1e4f511ba5ac88a55656dfe8316fce85",  # thostmduserapi_se
}

rc = 0

import openctp_ctp  # noqa: E402 - 脚本先执行环境准备再导入 openctp_ctp，导入不在文件顶部

print("[check] import openctp_ctp OK, version =", getattr(openctp_ctp, "__version__", "?"))
from openctp_ctp import thostmduserapi as md  # noqa: E402, F401 - 环境准备后导入 md/td 子模块以验证可用，模块本身不直接使用
from openctp_ctp import thosttraderapi as td  # noqa: E402 - 环境准备后导入 td 子模块以验证可用，导入不在文件顶部

print("[check] md/trade api modules imported OK")
print("[check] CreateFtdcTraderApi =", bool(td.CThostFtdcTraderApi.CreateFtdcTraderApi))


def check_lib(path: str) -> bool:
    if not os.path.exists(path):
        print(f"[check] 缺失库文件: {path}")
        return False
    with open(path, "rb") as handle:
        data = handle.read()
    md5 = hashlib.md5(data).hexdigest()
    tts_marker = b"openctp-tts" in data
    ok = tts_marker or md5 in KNOWN_TTS_MD5
    tags = []
    if tts_marker:
        tags.append("marker=openctp-tts")
    if md5 in KNOWN_TTS_MD5:
        tags.append("md5=known-TTS")
    verdict = "MATCH-TTS" if ok else "NOT-TTS"
    print(f"[check] {os.path.basename(path)}: md5={md5} {' '.join(tags) or '-'} -> {verdict}")
    return ok


trader = next(iter(sorted(glob.glob(
    os.path.join(LIBDIR, "libthosttraderapi_se-*.so")))), "")
market = next(iter(sorted(glob.glob(
    os.path.join(LIBDIR, "libthostmduserapi_se-*.so")))), "")

for path in (trader, market):
    if not check_lib(path):
        rc = 1

# 绑定模块必须解析到镜像内 openctp_ctp.libs，不能串用系统库。
for ext in ("_thosttraderapi.so", "_thostmduserapi.so"):
    mod = os.path.join(SITE, "openctp_ctp", ext)
    out = subprocess.run(["ldd", mod], capture_output=True, text=True).stdout
    print(f"[check] ldd {ext}:")
    for line in out.splitlines():
        if "thost" in line:
            print("   ", line.strip())
            if "openctp_ctp.libs" not in line:
                rc = 1

sys.exit(rc)
