#!/usr/bin/env bash
# test-only 容器入口：先做 TTS import 自检；有 CTP_TTS_* 凭证才跑 md 登录探针。
# 无凭证时只完成自检并以 exit 10 标记 BLOCKED，不发起任何网络连接。
set -uo pipefail

mkdir -p /tmp/ctpflow/login
python3 /opt/openctp-test/check_import.py || exit 1

if [ -n "${CTP_TTS_USER_ID:-}" ] && [ -n "${CTP_TTS_PASSWORD:-}" ]; then
  echo "[tts] 凭证齐备，运行 md 登录探针（仅登录，不下单/撤单；值不打印）"
  exec python3 /opt/openctp-test/login_probe.py
fi

echo "[tts] 无凭证：仅完成镜像 import/TTS 库自检；登录探针 BLOCKED(凭证)"
exit 10
