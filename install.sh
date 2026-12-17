#!/bin/sh
# 电商财务技能安装脚本（macOS / Linux）
# 用法：curl -fsSL https://raw.githubusercontent.com/zhouxxx123123/dianshang-caiwu/main/install.sh | sh
# 说明：仅在底部 main 中执行；所有逻辑封装在函数内。
# 安全升级：仅精确匹配已发布 v1.0.0 全文件清单与哈希、且无软链的托管目录可升级；
# 常规 __pycache__ 仅作跳过校验并保留兼容缓存；备份放技能扫描目录外，失败回滚。

main() {
  init_config
  trap_cleanup
  require_checksum_configured
  check_prerequisites
  resolve_initial_target
  prepare_parent_dir
  make_stage
  prepare_manifests
  preflight_existing
  download_package
  verify_package_sha256
  validate_archive
  extract_and_validate
  build_new_manifest
  acquire_landing_lock
  recheck_and_apply
  log "安装完成：${ACTIVE_TARGET}（${SKILL_VERSION}）"
  print_next_step
}

init_config() {
  SKILL_NAME="dianshang-caiwu"
  SKILL_VERSION="v1.1.0"
  OLD_VERSION="v1.0.0"
  SKILLS_REL="skills"
  AGENTS_SKILLS_DIR="$HOME/.agents/$SKILLS_REL"
  TARGET="$AGENTS_SKILLS_DIR/$SKILL_NAME"
  CODEX_SKILLS_DIR="$HOME/.codex/$SKILLS_REL"
  CODEX_TARGET="$CODEX_SKILLS_DIR/$SKILL_NAME"
  ACTIVE_TARGET=""
  ACTIVE_PARENT=""
  LOCK_DIR=""
  LOCK_ACQUIRED=0
  TARBALL_URL="https://github.com/zhouxxx123123/dianshang-caiwu/releases/download/v1.1.0/dianshang-caiwu.tar.gz"
  TARBALL_SHA256="212ec7ace9e446f038f206d2a8861bae560f0da614abf0c94134605a745c80b2"
  BACKUP_ROOT="$HOME/.local/state/$SKILL_NAME/backups"
  STAGE=""
  BACKUP_DIR=""
  ROLLBACK_NEEDED=0
  INSTALLED_NEW=0
  ROLLBACK_INCOMPLETE=0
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
  trap 'on_exit' EXIT
  trap 'on_signal' HUP INT TERM
}

on_exit() {
  trap - EXIT HUP INT TERM
  rollback_install
  release_landing_lock
  cleanup_stage
}

on_signal() {
  on_exit
  exit 1
}

cleanup_stage() {
  if [ -n "${STAGE:-}" ] && [ -d "$STAGE" ]; then
    if [ "${ROLLBACK_INCOMPLETE:-0}" -eq 1 ]; then
      err "回滚未完成，已保留临时目录：${STAGE}"
      return 0
    fi
    rm -rf "$STAGE"
  fi
}

rollback_install() {
  if [ "${ROLLBACK_NEEDED:-0}" -ne 1 ]; then
    return 0
  fi
  if [ "${INSTALLED_NEW:-0}" -eq 1 ] && { [ -e "$ACTIVE_TARGET" ] || [ -L "$ACTIVE_TARGET" ]; }; then
    if [ -e "$STAGE/failed-new" ] || [ -L "$STAGE/failed-new" ]; then
      err "回滚临时位置已占用，请从备份恢复：${BACKUP_DIR:-未知}"
      ROLLBACK_INCOMPLETE=1
    elif ! mv "$ACTIVE_TARGET" "$STAGE/failed-new" 2>/dev/null; then
      err "无法移走失败的新版本，请从备份恢复：${BACKUP_DIR:-未知}"
      ROLLBACK_INCOMPLETE=1
    fi
  fi
  if [ -e "$STAGE/old-tree" ] || [ -L "$STAGE/old-tree" ]; then
    if [ ! -e "$ACTIVE_TARGET" ] && [ ! -L "$ACTIVE_TARGET" ]; then
      if ! mv "$STAGE/old-tree" "$ACTIVE_TARGET" 2>/dev/null; then
        err "回滚失败，请从备份恢复：${BACKUP_DIR:-未知}"
        ROLLBACK_INCOMPLETE=1
      fi
    else
      err "回滚时目标位置已被占用，请从备份恢复：${BACKUP_DIR:-未知}"
      ROLLBACK_INCOMPLETE=1
    fi
  fi
  ROLLBACK_NEEDED=0
  INSTALLED_NEW=0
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
  for cmd in curl tar cat mktemp mkdir mv rmdir rm cp find grep awk sed sort cmp sleep; do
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

# 返回：0=路径不存在；1=已存在且带 SKILL.md 的目录；2=异常（会打印原因）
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

resolve_initial_target() {
  local target_status=0
  local codex_status=0
  inspect_existing "$TARGET" || target_status=$?
  if [ "$target_status" -eq 2 ]; then
    exit 1
  fi
  inspect_existing "$CODEX_TARGET" || codex_status=$?
  if [ "$codex_status" -eq 2 ]; then
    exit 1
  fi
  if [ "$target_status" -eq 1 ] && [ "$codex_status" -eq 1 ]; then
    die "检测到双目录冲突：${TARGET} 与 ${CODEX_TARGET} 同时存在，拒绝处理"
  fi
  if [ "$target_status" -eq 1 ]; then
    ACTIVE_TARGET="$TARGET"
    ACTIVE_PARENT="$AGENTS_SKILLS_DIR"
  elif [ "$codex_status" -eq 1 ]; then
    ACTIVE_TARGET="$CODEX_TARGET"
    ACTIVE_PARENT="$CODEX_SKILLS_DIR"
  else
    ACTIVE_TARGET="$TARGET"
    ACTIVE_PARENT="$AGENTS_SKILLS_DIR"
  fi
  LOCK_DIR="$ACTIVE_PARENT/.$SKILL_NAME.lock"
  return 0
}

reelect_target() {
  local target_status=0
  local codex_status=0
  inspect_existing "$TARGET" || target_status=$?
  if [ "$target_status" -eq 2 ]; then
    exit 1
  fi
  inspect_existing "$CODEX_TARGET" || codex_status=$?
  if [ "$codex_status" -eq 2 ]; then
    exit 1
  fi
  if [ "$target_status" -eq 1 ] && [ "$codex_status" -eq 1 ]; then
    die "检测到双目录冲突：${TARGET} 与 ${CODEX_TARGET} 同时存在，拒绝处理"
  fi
  if [ "$target_status" -eq 1 ]; then
    ACTIVE_TARGET="$TARGET"
  elif [ "$codex_status" -eq 1 ]; then
    ACTIVE_TARGET="$CODEX_TARGET"
  else
    ACTIVE_TARGET="$TARGET"
  fi
  return 0
}

prepare_parent_dir() {
  mkdir -p "$ACTIVE_PARENT" || die "无法创建目录：${ACTIVE_PARENT}"
  if [ -L "$ACTIVE_PARENT" ]; then
    die "${ACTIVE_PARENT} 是软链接，拒绝处理"
  fi
  if [ ! -d "$ACTIVE_PARENT" ]; then
    die "${ACTIVE_PARENT} 不是目录"
  fi
}

make_stage() {
  STAGE=$(mktemp -d "$ACTIVE_PARENT/.$SKILL_NAME.staging.XXXXXX") || die "无法创建临时目录"
  if [ -z "$STAGE" ] || [ ! -d "$STAGE" ]; then
    die "临时目录创建失败"
  fi
}

prepare_manifests() {
  cat > "$STAGE/v100.manifest" <<'EOF'
5a235b3b522471f51e8abbdcb2346a55de87d2d264ed36d778d3102e3a9cdf57 SKILL.md
74834f06d6d9b2c8fef27a45da78f5a0dbea2d234b238cf6b70a09ee51bfd4f1 agents/openai.yaml
c2ec0bee741f50d66fcb0f5c926f3c29b118b7add08d12c46b631d26666d5527 references/仓配.md
3ea152a794102590afe6212b4836c8ece5b1245130fee9106a06f4c553828a30 references/命令入口.md
69de469d71e23c48b770aee407de3fd79e31187ab8a586b07d66c8f77194887d references/售后.md
4a19df2ae1d5ad41575dcc721a4a1af62227ba9a5b88a8207ec910511d6287ee references/安装引导.md
ad31e23ec616afab09fc24e17c5418ba354c363c612f472bf5edf83ca56bc7f8 references/成本与月末.md
c3bed27e9a0c17ced45f7f3feab23b0087b5bf7d642e92eb07a92f98d6d37980 references/日常记账.md
37f61f604c9d58eb1db4f5859e37eac368d887ba18db5aeeb178b915d95920bd references/经营.md
73cca42e546b12681e092266ff98f451d954374d1cb73fcad4976498d56c0977 references/进销存.md
79cf812628e70640dca8abde5700c9691aedae2b8debd97905d54fa9ccd8add4 references/飞书后台.md
8f228083786059283caa597115b8645c044b798f40fd410d9214ae48bebb2525 references/首次使用.md
735c87f19048e59a6e2abeee890dee910502125371402847c72ace33fc8b73f3 scripts/fifo.py
0fabd3840b0a1cff8c25fec831965ffe89d2f293e94164263e76a094670d5b75 scripts/post_io.py
2c99096c3bc30283ace310d2a4ed627cdcb38fef22a11f6b4f56deb6307908ec scripts/posting.py
c0a399fdcb831c36d5ea4b196dc6e22eca08ee4cce2b101585db1c0eb490157b scripts/仓配.py
b82e0745c9a6af6f46e527c75903095dbff4f5c92cd2cfc89ee48bdf50f27786 scripts/售后.py
457053734bf9c303620a9f2ac64daf3c4a68a560acc6f5521159b62bf0f0d084 scripts/安装.py
0b31c2334763e626ecc4228794549158f845f16c90b2e36f5cc7ded5b3ee8ec6 scripts/安装环境.py
03fb5be7d446927f94065e135d7bd4c63314ac48fe4ea8df90837149f4645b7f scripts/应用接入.py
ecc2b583c2d7772581aac23607ea200fa885a1863509f51be2f76881e640fa9a scripts/成本.py
634dbb3d26facc14e63db550fc33dfbec6bd53e95d01c7bd18af700343e20ac7 scripts/成本来源.py
14d57f6daf525f10df8ddca2f93cb42ed2161ef5ea8fc87161eb4d74338b64a4 scripts/月末核对.py
6e72dde7f67c0fb5542958a7ec33f6601955960b185a9e04f197c9ab80790b36 scripts/浏览器环境.py
b2ac0f5be4e9a67069d7f58bd959fb34dc2c5447c64e4539bfe5707b6684da20 scripts/自动配置.py
ccad558ff36711c71a8669a336c9495f9a9eee4f970c8326310e7c6f8314eef6 scripts/记一笔.py
2185e4ba5cce563bb4ff05981ef829988f13826ca2a89b815947e6b64c978f79 scripts/账本接入.py
89d3a26ef68d7662c2165cbf14742dcd7564e41a7b69a56a349c9bc27d1a385c scripts/账本接口.py
1e37cf7d91996203913b49e7d10f83733605be7f3d3f4ab431e819c148fd6faf scripts/账本绑定.py
35025c0a1a350013a76c2632f28c0bc1c44214dd35baf69a452333f7d9c88e05 scripts/账目.py
537cc5f5350220c0ad6086c230d7b341da0a7e6bf1c9b5cd71084c31e510df17 scripts/运营.py
582156c2219e61b551245cf970ae72b04c6a5d4480025447f6d8a5c61742dfd1 scripts/进销.py
a029aac7e642e9741d42baaadd8ee5bb01744b9e7d2409e5ef8e29f54f035e16 scripts/飞书后台.py
EOF
  if [ ! -s "$STAGE/v100.manifest" ]; then
    die "无法准备 v1.0.0 校验清单"
  fi
}

preflight_existing() {
  local status=0
  inspect_existing "$ACTIVE_TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 1 ]; then
    if ! validate_tree_safe "$ACTIVE_TARGET"; then
      exit 1
    fi
  fi
  return 0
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
    die "SHA256 校验失败：期望 ${TARBALL_SHA256}，实际 ${actual}"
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
  if grep -E '[[:space:]]' "$manifest" >/dev/null 2>&1; then
    die "安装包包含带空白字符的路径"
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
  tar -x -m -z -f "$archive" -C "$unpack" --no-same-owner 2>/dev/null || die "安装包解压失败"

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

build_new_manifest() {
  local src="$STAGE/unpack/$SKILL_NAME"
  if ! (
    cd "$src" || exit 1
    find . -type f -print | sed 's#^\./##' | LC_ALL=C sort | while IFS= read -r rel; do
      hash=$(sha256_of "$rel") || exit 1
      printf '%s %s\n' "$hash" "$rel"
    done
  ) > "$STAGE/new.manifest"; then
    die "无法生成新版本文件校验清单"
  fi
  if [ ! -s "$STAGE/new.manifest" ]; then
    die "新版本文件校验清单为空"
  fi
}

# 校验目录不含软链、特殊文件；常规 __pycache__ 仅允许直接存放 .pyc 普通文件。
validate_tree_safe() {
  local root="$1"
  local rel=""
  local pc=""

  if [ -L "$root" ]; then
    err "$root 是软链接，拒绝处理"
    return 2
  fi
  if [ ! -d "$root" ]; then
    err "$root 不是目录，拒绝处理"
    return 2
  fi
  if [ -n "$(find "$root" -type l -print 2>/dev/null)" ]; then
    err "$root 含软链接，拒绝处理"
    return 2
  fi
  if [ -n "$(find "$root" ! -type f ! -type d -print 2>/dev/null)" ]; then
    err "$root 含特殊文件，拒绝处理"
    return 2
  fi
  if ! (
    cd "$root" || exit 1
    find . -type d -name __pycache__ -print | sed 's#^\./##' | LC_ALL=C sort
  ) > "$STAGE/pycache.rel" 2>/dev/null; then
    err "$root 无法读取缓存目录，拒绝处理"
    return 2
  fi

  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    pc="$root/$rel"
    if [ -n "$(find "$pc" -mindepth 1 -type d -print 2>/dev/null)" ]; then
      err "$root 的 __pycache__ 结构非常规，拒绝处理"
      return 2
    fi
    if [ -n "$(find "$pc" -mindepth 1 -type f ! -name '*.pyc' -print 2>/dev/null)" ]; then
      err "$root 的 __pycache__ 含非 .pyc 文件，拒绝处理"
      return 2
    fi
  done < "$STAGE/pycache.rel"
  return 0
}

# 0=完全匹配（忽略常规 __pycache__）；1=不一致；2=无法校验
compare_tree_to_manifest() {
  local root="$1"
  local manifest="$2"
  local expected_hash=""
  local rel=""
  local actual_hash=""
  local parent=""

  if ! awk '{ if (NF < 2) exit 1; print $2 }' "$manifest" | LC_ALL=C sort > "$STAGE/expected.files"; then
    return 2
  fi
  if ! awk '{ n = split($2, a, "/"); p = ""; for (i = 1; i < n; i++) { if (i == 1) p = a[i]; else p = p "/" a[i]; print p } }' "$manifest" | LC_ALL=C sort -u > "$STAGE/expected.dirs"; then
    return 2
  fi
  if ! (
    cd "$root" || exit 1
    find . -type d -name __pycache__ -prune -o -type f -print | sed 's#^\./##' | LC_ALL=C sort
  ) > "$STAGE/actual.files" 2>/dev/null; then
    return 2
  fi
  if ! (
    cd "$root" || exit 1
    find . -type d -name __pycache__ -prune -o -type d -print | sed 's#^\./##' | awk '$0 != "." { print }' | LC_ALL=C sort
  ) > "$STAGE/actual.dirs" 2>/dev/null; then
    return 2
  fi

  if ! cmp -s "$STAGE/expected.files" "$STAGE/actual.files"; then
    return 1
  fi
  if ! cmp -s "$STAGE/expected.dirs" "$STAGE/actual.dirs"; then
    return 1
  fi

  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    parent=${rel%/*}
    if [ "$parent" = "$rel" ]; then
      parent="."
    fi
    if ! grep -F -x "$parent" "$STAGE/expected.dirs" >/dev/null 2>&1; then
      return 1
    fi
  done < "$STAGE/pycache.rel"

  while IFS=' ' read -r expected_hash rel; do
    [ -n "$rel" ] || continue
    actual_hash=$(sha256_of "$root/$rel") || return 2
    if [ "$actual_hash" != "$expected_hash" ]; then
      return 1
    fi
  done < "$manifest"
  return 0
}

prepare_backup_dir() {
  local path="$HOME"
  local part=""

  for part in ".local" "state" "$SKILL_NAME" "backups"; do
    path="$path/$part"
    if [ -L "$path" ]; then
      die "备份目录含软链接，拒绝处理：$path"
    fi
    if [ ! -d "$path" ]; then
      mkdir "$path" || die "无法创建备份目录：$path"
    fi
    if [ -L "$path" ] || [ ! -d "$path" ]; then
      die "备份目录不可用：$path"
    fi
  done
  BACKUP_ROOT="$path"
}

verify_landed_tree() {
  if ! validate_tree_safe "$ACTIVE_TARGET"; then
    return 1
  fi
  if ! compare_tree_to_manifest "$ACTIVE_TARGET" "$STAGE/new.manifest"; then
    return 1
  fi
  return 0
}

upgrade_managed() {
  local src="$STAGE/unpack/$SKILL_NAME"
  local old_hold="$STAGE/old-tree"
  local status=0

  prepare_backup_dir
  BACKUP_DIR=$(mktemp -d "$BACKUP_ROOT/upgrade.XXXXXX") || die "无法创建原版本备份目录"
  log "检测到可安全升级的 ${OLD_VERSION} 托管目录，正在升级到 ${SKILL_VERSION}"

  if ! cp -pR "$ACTIVE_TARGET/." "$BACKUP_DIR/"; then
    rm -rf "$BACKUP_DIR" 2>/dev/null || true
    BACKUP_DIR=""
    die "备份原版本失败，未改动：${ACTIVE_TARGET}"
  fi
  if ! validate_tree_safe "$BACKUP_DIR"; then
    rm -rf "$BACKUP_DIR" 2>/dev/null || true
    BACKUP_DIR=""
    die "备份结构校验失败，未改动：${ACTIVE_TARGET}"
  fi
  compare_tree_to_manifest "$BACKUP_DIR" "$STAGE/v100.manifest" || status=$?
  if [ "$status" -ne 0 ]; then
    rm -rf "$BACKUP_DIR" 2>/dev/null || true
    BACKUP_DIR=""
    die "备份内容校验失败，未改动：${ACTIVE_TARGET}"
  fi
  if [ -e "$old_hold" ] || [ -L "$old_hold" ]; then
    rm -rf "$BACKUP_DIR" 2>/dev/null || true
    BACKUP_DIR=""
    die "临时回滚位置已存在，未改动：${ACTIVE_TARGET}"
  fi
  ROLLBACK_NEEDED=1
  if ! mv "$ACTIVE_TARGET" "$old_hold"; then
    ROLLBACK_NEEDED=0
    rm -rf "$BACKUP_DIR" 2>/dev/null || true
    BACKUP_DIR=""
    die "无法移开原版本，未改动：${ACTIVE_TARGET}"
  fi
  if [ -e "$ACTIVE_TARGET" ] || [ -L "$ACTIVE_TARGET" ]; then
    die "升级落地时目标位置被占用，已触发回滚"
  fi
  if ! mv -n "$src" "$ACTIVE_TARGET" || [ -e "$src" ]; then
    die "升级落地失败，已触发回滚"
  fi
  INSTALLED_NEW=1
  if ! verify_landed_tree; then
    die "升级后校验失败，已触发回滚"
  fi

  ROLLBACK_NEEDED=0
  INSTALLED_NEW=0
  log "原版本备份：$BACKUP_DIR"
}

acquire_landing_lock() {
  local attempts=0
  while [ "$attempts" -lt 150 ]; do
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

recheck_and_apply() {
  local status=0

  reelect_target
  inspect_existing "$ACTIVE_TARGET" || status=$?
  if [ "$status" -eq 2 ]; then
    exit 1
  fi
  if [ "$status" -eq 0 ]; then
    ACTIVE_TARGET="$TARGET"
    move_into_place
    return 0
  fi

  if ! validate_tree_safe "$ACTIVE_TARGET"; then
    exit 1
  fi

  status=0
  compare_tree_to_manifest "$ACTIVE_TARGET" "$STAGE/new.manifest" || status=$?
  if [ "$status" -eq 0 ]; then
    log "已安装：${ACTIVE_TARGET}（${SKILL_VERSION}，未改动）"
    print_next_step
    exit 0
  fi
  if [ "$status" -eq 2 ]; then
    die "目标目录内容无法校验，拒绝覆盖：${ACTIVE_TARGET}"
  fi

  status=0
  compare_tree_to_manifest "$ACTIVE_TARGET" "$STAGE/v100.manifest" || status=$?
  if [ "$status" -eq 0 ]; then
    upgrade_managed
    return 0
  fi
  if [ "$status" -eq 2 ]; then
    die "目标目录内容无法校验，拒绝覆盖：${ACTIVE_TARGET}"
  fi
  die "目标目录存在本地改动、陌生文件或冲突目录，拒绝覆盖：${ACTIVE_TARGET}"
}

move_into_place() {
  local src="$STAGE/unpack/$SKILL_NAME"

  if [ -e "$ACTIVE_TARGET" ] || [ -L "$ACTIVE_TARGET" ]; then
    die "目标目录已出现，未覆盖：${ACTIVE_TARGET}"
  fi
  mv -n "$src" "$ACTIVE_TARGET" || die "无法移动到目标目录：${ACTIVE_TARGET}"
  if [ -e "$src" ]; then
    die "目标目录已存在，未覆盖：${ACTIVE_TARGET}"
  fi
  if [ -L "$ACTIVE_TARGET" ] || [ ! -d "$ACTIVE_TARGET" ]; then
    die "安装落地校验失败：${ACTIVE_TARGET}"
  fi
  if [ -e "$ACTIVE_TARGET/$SKILL_NAME" ] || [ -L "$ACTIVE_TARGET/$SKILL_NAME" ]; then
    die "安装落地校验失败：检测到目录嵌套：${ACTIVE_TARGET}/$SKILL_NAME"
  fi
  if ! verify_landed_tree; then
    if ! mv "$ACTIVE_TARGET" "$STAGE/failed-new" 2>/dev/null; then
      err "无法移走失败的新版本：${ACTIVE_TARGET}"
    fi
    die "安装落地内容校验失败：${ACTIVE_TARGET}"
  fi
}

main "$@"
