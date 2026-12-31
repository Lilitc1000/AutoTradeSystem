#!/usr/bin/env bash
# 构建 test-only 的 openctp/TTS 兼容镜像（默认 devcontainer-app:tts-test）。
#
# 设计：基于生产镜像 devcontainer-app:latest，仅把 openctp_ctp 自带的 CTP 共享库
# 替换为 TTS 6.7.11 的同名 hashed 库。TTS 二进制不进 git、也不落仓库目录——
# 构建上下文在 mktemp 临时目录，容器内 hashed 文件名在构建时从基础镜像动态探测，
# 不把 openctp 版本写死。
#
# TTS 库来源：
#   1. TTS_LIBS_DIR 显式指定（离线/已有库）：只校验两个 .so 存在，缺文件即报错，
#      不会自动下载或覆盖。
#   2. 未指定：使用本机缓存 $XDG_CACHE_HOME/ats/tts_<ver>（回退 $HOME/.cache），
#      缓存缺失/损坏时从 openctp 官方包下载，校验 ZIP SHA256 与两个 .so 的 MD5 后
#      原子写入缓存。缓存目录不在仓库内。
#
# 用法：
#   bash .devcontainer/build-tts-test.sh                    # 自动缓存/下载
#   TTS_LIBS_DIR=/path/to/tts_libs bash .devcontainer/build-tts-test.sh
#   TTS_SKIP_DOWNLOAD=1 bash .devcontainer/build-tts-test.sh  # 强制离线（缓存缺失则失败）
#   bash .devcontainer/build-tts-test.sh --no-cache           # 其余参数透传 docker build
#
# 环境变量（只影响构建，不含凭证）：
#   TTS_LIBS_DIR        TTS 库目录，需含 thosttraderapi_se.so / thostmduserapi_se.so
#   TTS_VERSION         已知版本，默认 6.7.11（未知版本直接报错）
#   TTS_SKIP_DOWNLOAD   设为 1 时禁止联网下载，缓存缺失即失败
#   XDG_CACHE_HOME      缓存根，默认 $HOME/.cache
#   ATS_TEST_BASE_IMAGE 基础镜像，默认 devcontainer-app:latest
#   ATS_TTS_TEST_IMAGE  目标镜像，默认 devcontainer-app:tts-test
#   ATS_OPENCTP_SITE    openctp_ctp 安装目录，默认 /usr/local/lib/python3.12/site-packages
set -euo pipefail

BASE_IMAGE="${ATS_TEST_BASE_IMAGE:-devcontainer-app:latest}"
TARGET_IMAGE="${ATS_TTS_TEST_IMAGE:-devcontainer-app:tts-test}"
SITE="${ATS_OPENCTP_SITE:-/usr/local/lib/python3.12/site-packages}"
LIBDIR="$SITE/openctp_ctp.libs"
TTS_VERSION="${TTS_VERSION:-6.7.11}"
TTS_SKIP_DOWNLOAD="${TTS_SKIP_DOWNLOAD:-0}"

die() { echo "[tts] ERROR: $*" >&2; exit 2; }

# 已知版本清单：新增版本必须同时登记 ZIP 地址、ZIP SHA256 与两个 .so 的 MD5。
known_meta() {
  case "$1" in
    6.7.11)
      TTS_ZIP_URL="http://www.openctp.cn/download/CTPAPI/TTS/tts_6.7.11.zip"
      TTS_ZIP_SHA256="f9d4aec4aa3b3d1ec9f0587d37a447f6bfe4158745226279cc078257faa3a6ee"
      TTS_TRADER_MD5="58d8ae9f00a6d2c37232d6bf65c5b214"
      TTS_MD_MD5="1e4f511ba5ac88a55656dfe8316fce85"
      ;;
    *)
      return 1
      ;;
  esac
}
known_meta "$TTS_VERSION" || die "未知 TTS_VERSION=$TTS_VERSION（已知版本：6.7.11）"

# 校验目录内两个 .so 的 MD5；dir 为库目录。
verify_md5() {
  local dir="$1" f actual want
  for pair in "thosttraderapi_se.so:$TTS_TRADER_MD5" "thostmduserapi_se.so:$TTS_MD_MD5"; do
    f="${pair%%:*}"; want="${pair##*:}"
    if [ ! -f "$dir/$f" ]; then
      echo "[tts] 缺少文件: $dir/$f" >&2
      return 1
    fi
    actual="$(md5sum "$dir/$f" | cut -d' ' -f1)"
    if [ "$actual" != "$want" ]; then
      echo "[tts] MD5 不匹配: $dir/$f 实际=$actual 期望=$want" >&2
      return 1
    fi
  done
  return 0
}

# 从 openctp 官方包下载、校验并原子写入缓存目录。
download_and_cache() {
  command -v curl >/dev/null 2>&1 || die "自动下载需要 curl，但未找到；可改用 TTS_LIBS_DIR 指定离线库"
  command -v python3 >/dev/null 2>&1 || die "解压需要 python3，但未找到；可改用 TTS_LIBS_DIR 指定离线库"
  command -v sha256sum >/dev/null 2>&1 || die "校验需要 sha256sum，但未找到"

  local tmp zip extract inner staging cache_parent
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/ats-tts-dl.XXXXXX")"
  zip="$tmp/tts.zip"

  echo "[tts] 下载 $TTS_ZIP_URL"
  if ! curl -fL --retry 3 --connect-timeout 15 -o "$zip" "$TTS_ZIP_URL"; then
    rm -rf "$tmp"
    die "下载失败: $TTS_ZIP_URL（可设置 TTS_LIBS_DIR 使用离线库）"
  fi

  local got
  got="$(sha256sum "$zip" | cut -d' ' -f1)"
  if [ "$got" != "$TTS_ZIP_SHA256" ]; then
    rm -rf "$tmp"
    die "ZIP SHA256 校验失败: 实际=$got 期望=$TTS_ZIP_SHA256"
  fi
  echo "[tts] ZIP SHA256 OK: $got"

  extract="$tmp/extract"
  mkdir -p "$extract"
  if ! python3 -m zipfile -e "$zip" "$extract"; then
    rm -rf "$tmp"
    die "解压失败: $zip"
  fi
  inner="$extract/tts_${TTS_VERSION}/lin64"
  if [ ! -d "$inner" ]; then
    rm -rf "$tmp"
    die "解压后未找到目录: $inner"
  fi
  if ! verify_md5 "$inner"; then
    rm -rf "$tmp"
    die "解压出的 TTS 库 MD5 校验失败（包内容与已知版本不符）"
  fi
  echo "[tts] 库 MD5 OK"

  # 原子放入缓存：先在缓存父目录建 staging 目录，再整体 rename。
  cache_parent="$(dirname "$CACHE_DIR")"
  mkdir -p "$cache_parent"
  staging="$(mktemp -d "$cache_parent/.tts_stage.XXXXXX")"
  if ! cp "$inner/thosttraderapi_se.so" "$staging/thosttraderapi_se.so" \
     || ! cp "$inner/thostmduserapi_se.so" "$staging/thostmduserapi_se.so"; then
    rm -rf "$staging" "$tmp"
    die "复制库到缓存 staging 失败: $staging"
  fi
  chmod 0644 "$staging"/*.so
  rm -rf "$CACHE_DIR"
  mv "$staging" "$CACHE_DIR"
  staging=""
  rm -rf "$tmp"
  echo "[tts] 已缓存到: $CACHE_DIR"
}

# 解析 TTS 库目录。
if [ -n "${TTS_LIBS_DIR:-}" ]; then
  # 显式指定：只校验存在，不下载、不覆盖。
  for f in thosttraderapi_se.so thostmduserapi_se.so; do
    [ -f "$TTS_LIBS_DIR/$f" ] || die "TTS_LIBS_DIR 缺少文件: $TTS_LIBS_DIR/$f（显式指定时不会自动下载）"
  done
  echo "[tts] 使用显式 TTS_LIBS_DIR: $TTS_LIBS_DIR"
else
  cache_root="${XDG_CACHE_HOME:-${HOME:-/root}/.cache}"
  CACHE_DIR="$cache_root/ats/tts_${TTS_VERSION}"
  case "$CACHE_DIR" in
    */ats/tts_*) : ;;
    *) die "内部错误：缓存路径异常: $CACHE_DIR" ;;
  esac

  if verify_md5 "$CACHE_DIR" >/dev/null 2>&1; then
    TTS_LIBS_DIR="$CACHE_DIR"
    echo "[tts] 命中缓存: $CACHE_DIR"
  else
    if [ "$TTS_SKIP_DOWNLOAD" = "1" ]; then
      die "TTS_SKIP_DOWNLOAD=1 且缓存缺失/损坏: $CACHE_DIR（离线模式下请用 TTS_LIBS_DIR 指定已有库）"
    fi
    echo "[tts] 缓存缺失或损坏: $CACHE_DIR，尝试自动下载"
    download_and_cache
    # 下载后再次校验，防止损坏缓存进入构建。
    verify_md5 "$CACHE_DIR" || die "缓存写入后校验失败: $CACHE_DIR"
    TTS_LIBS_DIR="$CACHE_DIR"
  fi
fi

command -v docker >/dev/null 2>&1 || { echo "缺少命令: docker" >&2; exit 2; }

# 从基础镜像探测 openctp_ctp 实际的 hashed 库文件名（不同 openctp 版本后缀会变）。
probe_lib() {
  docker run --rm --entrypoint bash "$BASE_IMAGE" -c "ls $LIBDIR/$1" 2>/dev/null \
    | head -n1 | xargs -r basename
}
trader_lib="$(probe_lib 'libthosttraderapi_se-*.so')"
md_lib="$(probe_lib 'libthostmduserapi_se-*.so')"
if [ -z "$trader_lib" ] || [ -z "$md_lib" ]; then
  echo "基础镜像内未找到 openctp_ctp hashed 库：$BASE_IMAGE（先构建生产镜像）" >&2
  exit 3
fi
echo "[build] 基础镜像: $BASE_IMAGE"
echo "[build] 目标镜像: $TARGET_IMAGE"
echo "[build] TTS 库目录: $TTS_LIBS_DIR"
echo "[build] 覆盖: $trader_lib / $md_lib"

ctx="$(mktemp -d)"
trap 'rm -rf "$ctx"' EXIT
cp "$TTS_LIBS_DIR/thosttraderapi_se.so" "$ctx/thosttraderapi_se.so"
cp "$TTS_LIBS_DIR/thostmduserapi_se.so" "$ctx/thostmduserapi_se.so"

cat > "$ctx/Dockerfile" <<EOF
# 由 .devcontainer/build-tts-test.sh 生成（临时构建上下文，不入库）
FROM $BASE_IMAGE
COPY thosttraderapi_se.so $LIBDIR/$trader_lib
COPY thostmduserapi_se.so  $LIBDIR/$md_lib
LABEL org.opencontainers.image.title="devcontainer-app-tts-test"
LABEL ats.purpose="openctp TTS compatibility, test-only"
EOF

docker build -t "$TARGET_IMAGE" "$@" "$ctx"

# 自检：镜像内两库 md5 必须与 TTS 源一致（证明覆盖生效、没有命中旧层）。
fail=0
for pair in "thosttraderapi_se.so:$trader_lib" "thostmduserapi_se.so:$md_lib"; do
  src="${pair%%:*}"; dst="${pair##*:}"
  src_md5="$(md5sum "$TTS_LIBS_DIR/$src" | cut -d' ' -f1)"
  img_md5="$(docker run --rm --entrypoint md5sum "$TARGET_IMAGE" "$LIBDIR/$dst" | cut -d' ' -f1)"
  if [ "$src_md5" = "$img_md5" ]; then
    echo "[build] OK $dst md5=$img_md5 (MATCH-TTS)"
  else
    echo "[build] FAIL $dst 镜像 md5=$img_md5 源 md5=$src_md5" >&2
    fail=1
  fi
done
[ "$fail" -eq 0 ] || exit 4

echo "[build] 完成：$TARGET_IMAGE"
