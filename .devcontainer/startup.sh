#!/bin/bash
# AutoTradeSystem 容器入口（PID 1）。
#
# 教训（来自 doc_process_studio）：该脚本作为 PID 1 运行时，
# set -euo pipefail 下任一命令失败都会让整个容器退出，表现为
# "容器打不开/点击没反应"。因此这里刻意不用 set -e：
# 每一步失败只记录日志，绝不影响容器存活。

LOG_DIR=/workspace/.devcontainer/logs
mkdir -p "$LOG_DIR"
echo "[startup] $(date -u +%FT%TZ) container up, workspace=/workspace" >> "$LOG_DIR/startup.log"

# sshd：ats.py 远程操作通道（Windows 侧 SSH 2223 -> 容器 22）
mkdir -p /var/run/sshd
# SFTP 固定用 internal-sftp（sshd 内置，不依赖外部 sftp-server 二进制；
# 2026-10-16 实测外部版在本环境路径解析不稳定，internal-sftp 一次配稳）
sed -i 's|^Subsystem.*sftp.*|Subsystem sftp internal-sftp|' /etc/ssh/sshd_config 2>/dev/null || true
if ! pgrep -x sshd > /dev/null 2>&1; then
    /usr/sbin/sshd >> "$LOG_DIR/sshd.log" 2>&1 \
        || echo "[startup] sshd 启动失败（不影响容器存活，ats.py 将不可用）" >> "$LOG_DIR/startup.log"
fi
echo "[startup] sshd ready on :22 (host 2223)" >> "$LOG_DIR/startup.log"

# editable 注册（M2-c）：镜像已含全部第三方依赖（Dockerfile pip 直装）；
# 这里只做秒级注册（--no-deps，避免 9p 挂载上的慢构建曾卡 10 分钟+）。
# openctp-ctp 由 Dockerfile build 阶段安装+patch（镜像内含，此处不装——
# 避免 pip 重装覆盖 patch 过的 .so）。
if ! python3 -c 'import futures_trading' > /dev/null 2>&1; then
    echo "[startup] editable 注册 futures_trading ..." >> "$LOG_DIR/startup.log"
    (cd /workspace/backend && pip3 install --no-deps -q --break-system-packages -e .) \
        >> "$LOG_DIR/deps.log" 2>&1 \
        || echo "[startup] editable 注册失败（不影响容器存活，跑 verify_env.sh 排查）" >> "$LOG_DIR/startup.log"
    # pip 以 root 运行会在 bind mount 里留下 root 所有的 egg-info；交还给 vscode，
    # 否则后续 vscode 会话的构建/清理会被权限挡住（见 docs/agents/ops.md）。
    chown -R vscode:vscode /workspace/backend/src/*.egg-info /workspace/backend/*.egg-info 2>/dev/null || true
fi


# 测试库日志降噪：约束/幂等测试会产生 ERROR server log，但属于测试预期。
# 覆盖共享测试库、迁移模板库及崩溃残留的 autotrade_test_mig_* 临时库；
# 生产库保持默认。迁移 conftest 新建库时也会显式设置，这里负责历史残留。
if command -v psql > /dev/null 2>&1 && [ -f /workspace/.devcontainer/.env ]; then
    set -a
    . /workspace/.devcontainer/.env
    set +a
    TEST_DB_PREFIX="${POSTGRES_DB:-autotrade}_test"
    PGPASSWORD="${POSTGRES_PASSWORD}" psql -h db -U "${POSTGRES_USER:-autotrade}" -d postgres \
        -Atc "SELECT datname FROM pg_database WHERE datname LIKE '${TEST_DB_PREFIX}%'" \
        | while IFS= read -r db; do
            [ -n "$db" ] || continue
            PGPASSWORD="${POSTGRES_PASSWORD}" psql -h db -U "${POSTGRES_USER:-autotrade}" -d postgres \
                -c "ALTER DATABASE \"${db}\" SET log_min_messages = 'fatal'" \
                >> "$LOG_DIR/startup.log" 2>&1 \
                || echo "[startup] 测试库 ${db} 日志级别设置失败（不影响容器存活）" >> "$LOG_DIR/startup.log"
        done
fi

# 保持前台（PID 1 不得退出）
exec tail -f /dev/null
