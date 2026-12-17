#!/bin/sh
# 电商财务技能安装脚本（macOS / Linux）
# 用法：curl -fsSL https://raw.githubusercontent.com/zhouxxx123123/dianshang-caiwu/main/install.sh | sh
# 说明：仅在底部 main 中执行；所有逻辑封装在函数内。

main() {
  init_config
  trap_cleanup
  require_checksum_configured
  check_prerequisites

  local status=0
  inspect_existing "$TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 1 ]; then
    log "已安装：${TARGET}（未改动）"
    print_next_step
    exit 0
  fi

  status=0
  inspect_existing "$CODEX_TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 1 ]; then
    log "已在 $CODEX_TARGET 安装，跳过以避免重复安装（未改动）"
    print_next_step
    exit 0
  fi

  prepare_parent_dir
  make_stage
  download_package
  verify_package_sha256
  validate_archive
  extract_and_validate
  acquire_landing_lock
  recheck_before_move
  move_into_place
  release_landing_lock
  log "安装完成：$TARGET"
  print_next_step
}

init_config() {
  SKILL_NAME="dianshang-caiwu"
  SKILLS_REL="skills"
  AGENTS_SKILLS_DIR="$HOME/.agents/$SKILLS_REL"
  TARGET="$AGENTS_SKILLS_DIR/$SKILL_NAME"
  CODEX_TARGET="$HOME/.codex/$SKILLS_REL/$SKILL_NAME"
  LOCK_DIR="$AGENTS_SKILLS_DIR/.$SKILL_NAME.lock"
  LOCK_ACQUIRED=0
  TARBALL_URL="https://github.com/zhouxxx123123/dianshang-caiwu/releases/download/v1.0.0/dianshang-caiwu.tar.gz"
  TARBALL_SHA256="a221c74f76f8a59c390a02a099d90e5a20220149ff74d4cad519f088a4d5dd8f"
  STAGE=""
}

print_next_step() {
  log "打开 Codex 新会话，说：用电商财务技能，帮我接入公司的账本。"
}

log() {
  printf '%s\n' "$*"
}

err() {
  printf '%s\n' "错误：$*" >&2
}

die() {
  err "$*"
  exit 1
}

trap_cleanup() {
  trap 'cleanup_stage' EXIT HUP INT TERM
}

cleanup_stage() {
  if [ -n "${STAGE:-}" ] && [ -d "$STAGE" ]; then
    rm -rf "$STAGE"
  fi
  release_landing_lock
}

require_checksum_configured() {
  case "$TARBALL_SHA256" in
    *[!0-9a-f]*|'')
      die "发布包 SHA256 尚未回填，脚本不可用于正式安装"
      ;;
  esac
  if [ "${#TARBALL_SHA256}" -ne 64 ]; then
    die "发布包 SHA256 格式无效，脚本不可用于正式安装"
  fi
}

check_prerequisites() {
  for cmd in curl tar mktemp mkdir mv rm find grep awk sleep; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      die "缺少系统命令：$cmd"
    fi
  done
  if ! has_sha256_tool; then
    die "缺少 SHA256 工具（需要 shasum、sha256sum 或 openssl 之一）"
  fi
}

has_sha256_tool() {
  if command -v shasum >/dev/null 2>&1; then
    return 0
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    return 0
  fi
  if command -v openssl >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

sha256_of() {
  local file="$1"
  local out=""
  if command -v shasum >/dev/null 2>&1; then
    out=$(shasum -a 256 "$file") || return 1
    printf '%s\n' "${out%% *}"
    return 0
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    out=$(sha256sum "$file") || return 1
    printf '%s\n' "${out%% *}"
    return 0
  fi
  if command -v openssl >/dev/null 2>&1; then
    out=$(openssl dgst -sha256 "$file") || return 1
    printf '%s\n' "${out##* }"
    return 0
  fi
  return 1
}

# 返回：0=路径不存在；1=已正确安装；2=异常（会打印原因）
inspect_existing() {
  local path="$1"
  if [ -L "$path" ]; then
    err "$path 是软链接，拒绝处理"
    return 2
  fi
  if [ ! -e "$path" ]; then
    return 0
  fi
  if [ ! -d "$path" ]; then
    err "$path 已存在但不是目录"
    return 2
  fi
  if [ -L "$path/SKILL.md" ]; then
    err "$path/SKILL.md 是软链接，拒绝处理"
    return 2
  fi
  if [ ! -f "$path/SKILL.md" ]; then
    err "$path 已存在但缺少 SKILL.md，拒绝处理"
    return 2
  fi
  return 1
}

prepare_parent_dir() {
  mkdir -p "$AGENTS_SKILLS_DIR" || die "无法创建目录：$AGENTS_SKILLS_DIR"
  if [ -L "$AGENTS_SKILLS_DIR" ]; then
    die "$AGENTS_SKILLS_DIR 是软链接，拒绝处理"
  fi
  if [ ! -d "$AGENTS_SKILLS_DIR" ]; then
    die "$AGENTS_SKILLS_DIR 不是目录"
  fi
}

make_stage() {
  STAGE=$(mktemp -d "$AGENTS_SKILLS_DIR/.$SKILL_NAME.staging.XXXXXX") || die "无法创建临时目录"
  if [ -z "$STAGE" ] || [ ! -d "$STAGE" ]; then
    die "临时目录创建失败"
  fi
}

download_package() {
  local archive="$STAGE/package.tar.gz"
  log "正在下载安装包：$TARBALL_URL"
  curl -fsSL --retry 2 --connect-timeout 15 -o "$archive" "$TARBALL_URL" || die "下载失败：$TARBALL_URL"
  if [ ! -f "$archive" ] || [ ! -s "$archive" ]; then
    die "下载的安装包为空或不存在"
  fi
}

verify_package_sha256() {
  local archive="$STAGE/package.tar.gz"
  local actual=""
  actual=$(sha256_of "$archive") || die "无法计算安装包 SHA256"
  if [ "$actual" != "$TARBALL_SHA256" ]; then
    die "SHA256 校验失败：期望 $TARBALL_SHA256，实际 $actual"
  fi
}

validate_archive() {
  local archive="$STAGE/package.tar.gz"
  local manifest="$STAGE/manifest.txt"
  local verbose="$STAGE/verbose.txt"

  tar -tzf "$archive" > "$manifest" 2>/dev/null || die "无法读取安装包目录"
  if [ ! -s "$manifest" ]; then
    die "安装包为空"
  fi
  if grep -E '(^/|(^|/)\.\.(/|$))' "$manifest" >/dev/null 2>&1; then
    die "安装包包含非法路径"
  fi
  if grep -v -E "^$SKILL_NAME(/|$)" "$manifest" >/dev/null 2>&1; then
    die "安装包顶层目录异常"
  fi
  if grep -E '(^|/)(\._|\.DS_Store$|__pycache__/|\.git/)' "$manifest" >/dev/null 2>&1; then
    die "安装包包含缓存或系统附加文件"
  fi
  if ! grep -F -x "$SKILL_NAME/SKILL.md" "$manifest" >/dev/null 2>&1; then
    die "安装包缺少 $SKILL_NAME/SKILL.md"
  fi

  tar -tvzf "$archive" > "$verbose" 2>/dev/null || die "无法读取安装包条目"
  if awk '{ c = substr($1, 1, 1); if (c != "-" && c != "d") exit 1 }' "$verbose"; then
    :
  else
    die "安装包包含软链接、硬链接或特殊文件"
  fi
}

extract_and_validate() {
  local archive="$STAGE/package.tar.gz"
  local unpack="$STAGE/unpack"
  local src="$unpack/$SKILL_NAME"

  mkdir -p "$unpack" || die "无法创建解包目录"
  tar -xzf "$archive" -C "$unpack" --no-same-owner 2>/dev/null || die "安装包解压失败"

  if [ -L "$src" ]; then
    die "解包目录为软链接，拒绝处理"
  fi
  if [ ! -d "$src" ]; then
    die "解包目录结构异常：缺少 $SKILL_NAME/"
  fi
  if [ -L "$src/SKILL.md" ] || [ ! -f "$src/SKILL.md" ]; then
    die "解包后缺少有效的 SKILL.md"
  fi
  if [ -n "$(find "$src" -type l -print 2>/dev/null)" ]; then
    die "解包内容包含软链接，拒绝处理"
  fi
  if [ -n "$(find "$src" ! -type f ! -type d -print 2>/dev/null)" ]; then
    die "解包内容包含特殊文件，拒绝处理"
  fi
}

acquire_landing_lock() {
  local attempts=0
  while [ "$attempts" -lt 25 ]; do
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      LOCK_ACQUIRED=1
      return 0
    fi
    attempts=$((attempts + 1))
    sleep 0.2
  done
  die "另一个安装正在进行，未能取得落地锁：$LOCK_DIR"
}

release_landing_lock() {
  if [ "${LOCK_ACQUIRED:-0}" -eq 1 ] && [ -n "${LOCK_DIR:-}" ]; then
    rmdir "$LOCK_DIR" 2>/dev/null || true
    LOCK_ACQUIRED=0
  fi
  return 0
}

recheck_before_move() {
  local status=0
  inspect_existing "$TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 1 ]; then
    log "已安装：${TARGET}（未改动）"
    print_next_step
    exit 0
  fi

  status=0
  inspect_existing "$CODEX_TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 1 ]; then
    log "已在 $CODEX_TARGET 安装，跳过以避免重复安装（未改动）"
    print_next_step
    exit 0
  fi
}

move_into_place() {
  local src="$STAGE/unpack/$SKILL_NAME"
  if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
    die "目标目录已出现，未覆盖：$TARGET"
  fi
  mv -n "$src" "$TARGET" || die "无法移动到目标目录：$TARGET"
  if [ -e "$src" ]; then
    die "目标目录已存在，未覆盖：$TARGET"
  fi
  if [ -L "$TARGET" ] || [ ! -d "$TARGET" ]; then
    die "安装落地校验失败：$TARGET"
  fi
  if [ -e "$TARGET/$SKILL_NAME" ] || [ -L "$TARGET/$SKILL_NAME" ]; then
    die "安装落地校验失败：检测到目录嵌套：$TARGET/$SKILL_NAME"
  fi
  if [ -L "$TARGET/SKILL.md" ] || [ ! -f "$TARGET/SKILL.md" ]; then
    die "安装落地校验失败：缺少 $TARGET/SKILL.md"
  fi
}

main "$@"
