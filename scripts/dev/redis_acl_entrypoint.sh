#!/bin/sh
# @owner dev
# @scope dev
# @stability stable
# @since 2026-12-02
# @doc scripts/README.md
#
# Redis 容器启动包装：用 REDIS_PASSWORD / REDIS_VALIDATION_PASSWORD 生成 ACL 文件
# （umask 077、容器内 /tmp，不落仓库/镜像），再 exec redis-server --aclfile。
#
# - default 用户：on #<sha256(REDIS_PASSWORD)> ~* &* +@all（API 及现有服务沿用默认用户，不变）
# - validation 用户：只允许 {生产/隔离前缀}:validation:* 与
#   {生产/隔离前缀}:proc:strategy_validation:*（autotrade / autotrade_e2e），
#   且只允许干跑队列/心跳所需的命令；无 +@all / +@dangerous，
#   不能 FLUSHALL、不能读写交易/行情 key
#
# 密码只经环境变量传入，本脚本不 echo/不 set -x、不把密码写进命令行参数。
# 其余 redis-server 参数由 compose 的 command 透传（保持 appendonly no / save ""）。

set -eu

: "${REDIS_PASSWORD:?REDIS_PASSWORD 未设置}"
: "${REDIS_VALIDATION_PASSWORD:?REDIS_VALIDATION_PASSWORD 未设置}"

ACL_DIR="${REDIS_ACL_DIR:-/tmp/redis-acl}"
ACL_FILE="$ACL_DIR/users.acl"

# ACL 文件里只写密码的 SHA-256（`#<hex>` 形式），不落明文密码，也不受特殊字符影响
_acl_hash() {
    printf '%s' "$1" | sha256sum | cut -d' ' -f1
}

# ACL 命令白名单：连接/握手（redis-py 会发 CLIENT SETINFO）、字符串/过期、列表。
# 刻意不含 KEYS/SCAN/FLUSHALL/CONFIG/EVAL 等；不授予 @all/@dangerous。
VALIDATION_COMMANDS="+auth +ping +echo +select +quit +reset +hello +command \
+client|setinfo +client|setname +client|getname +client|id \
+get +set +del +exists +expire +lpush +brpop +lrem +lrange +llen"

# 0700 目录 + 0600 文件；先删旧文件，避免上次启动残留或权限放宽
umask 077
mkdir -p "$ACL_DIR"
chmod 700 "$ACL_DIR"
rm -f "$ACL_FILE"

{
    printf 'user default on #%s ~* &* +@all\n' "$(_acl_hash "$REDIS_PASSWORD")"
    # shellcheck disable=SC2086  # VALIDATION_COMMANDS 需要按空格拆成多个 ACL token
    printf 'user validation on #%s ~autotrade:validation:* ~autotrade_e2e:validation:* ~autotrade:proc:strategy_validation:* ~autotrade_e2e:proc:strategy_validation:* %s\n' \
        "$(_acl_hash "$REDIS_VALIDATION_PASSWORD")" "$VALIDATION_COMMANDS"
} >"$ACL_FILE"
chmod 600 "$ACL_FILE"

# 运维热加载支持：只生成 ACL 文件后退出，便于运行中的 redis 执行 `ACL LOAD`
# 应用新 pattern（不重启、不断连接、不丢 pub/sub）。仍不打印密码/ACL 内容。
if [ "${REDIS_ACL_GENERATE_ONLY:-0}" = "1" ]; then
    printf 'ACL 文件已生成：%s\n' "$ACL_FILE" >&2
    exit 0
fi

# 不打印密码、不打印 ACL 内容
exec redis-server --aclfile "$ACL_FILE" "$@"
