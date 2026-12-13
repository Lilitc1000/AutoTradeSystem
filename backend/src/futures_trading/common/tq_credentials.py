"""TQSDK 凭据加载：环境变量明文 → .env 明文 → .env 密文（TQ_*_ENC）。

`fetch_tq.py` 与 `processes/tq_stream.py` 的加载顺序与回退语义完全一致，
仅 `.devcontainer/.env` 相对各自文件的深度不同，因此由调用方传入路径。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


def load_tq_credentials(env_file: Path) -> tuple[str, str]:
    """按环境变量 → .env 明文 → .env 密文顺序读取 TQ 账号密码。

    密文解密失败按未配置返回空（由调用方提示缺凭据），不抛出异常。
    """
    user = os.getenv("TQ_USER", "")
    pwd = os.getenv("TQ_PASS", "")
    if user and pwd:
        return user, pwd
    if not env_file.exists():
        return "", ""
    user_plain = pass_plain = user_enc = pass_enc = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_USER_ENC="):
            user_enc = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS_ENC="):
            pass_enc = line.split("=", 1)[1].strip().strip('"')
    if user_plain and pass_plain:
        return user_plain, pass_plain
    if user_enc and pass_enc:
        with contextlib.suppress(Exception):  # 凭证解密失败（密钥轮换等）按未配置回退空
            from futures_trading.common.crypto import decrypt

            return decrypt(user_enc), decrypt(pass_enc)
    return "", ""
