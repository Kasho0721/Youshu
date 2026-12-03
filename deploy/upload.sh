#!/usr/bin/env bash
# 上传清单 = git tracked 文件 + frontend/dist/** + deploy/deploy.env（Mac 上运行）。
# 只上传这三类，绝不上传 ignored/untracked 文件（真实发票、.env、samples 等）。
# 用法：
#   bash deploy/upload.sh              # 校验配置并上传到 /srv/xiaoqi/app（rsync --delete）
#   bash deploy/upload.sh --list       # 只打印将上传的相对路径（供人工/测试确认）
#   bash deploy/upload.sh --dry-run    # 同 --list
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DEPLOY_ENV="$SCRIPT_DIR/deploy.env"
REMOTE_APP="/srv/xiaoqi/app"

if [ $# -ge 1 ]; then
  ARG1="$1"
else
  ARG1=""
fi
MODE="upload"
case "$ARG1" in
  ""|--upload) MODE="upload" ;;
  --list|--dry-run) MODE="list" ;;
  *) echo "用法：deploy/upload.sh [--list|--dry-run]" >&2; exit 2 ;;
esac

log() { printf '[upload] %s\n' "$*"; }
fail() { printf '[upload][错误] %s\n' "$*" >&2; exit 1; }

command -v git >/dev/null 2>&1 || fail "未找到 git"
cd "$REPO_ROOT"
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "deploy/upload.sh 必须在 git 仓库内运行"

MANIFEST="$(mktemp)"
STAGING=""
cleanup() {
  rm -f "$MANIFEST"
  if [ -n "$STAGING" ]; then
    rm -rf "$STAGING"
  fi
}
trap cleanup EXIT

# 1) tracked 文件（working tree 的 tracked 路径；内容以 HEAD 为准，发布前要求 clean）
# --list 输出必须保留原始 UTF-8 文件名：git 默认 core.quotePath=true 会把中文路径转义成
# "docs/...\344..."，既不可读，也与测试/人工比对的上传清单不一致。
# staging/上传仍使用 git archive HEAD，不受此选项影响。
git -c core.quotePath=false ls-files > "$MANIFEST"
# 2) 前端构建产物
if [ -d "$REPO_ROOT/frontend/dist" ]; then
  ( cd "$REPO_ROOT" && find frontend/dist -type f ) >> "$MANIFEST"
fi
# 3) 部署配置（未跟踪，但首次部署/后续发布都需要）
if [ -f "$DEPLOY_ENV" ]; then
  echo "deploy/deploy.env" >> "$MANIFEST"
fi
sort -u "$MANIFEST" -o "$MANIFEST"

if [ "$MODE" = "list" ]; then
  cat "$MANIFEST"
  exit 0
fi

# ---------------- 上传模式：校验配置并 staging 后 rsync ----------------
if [ -n "$(git status --porcelain)" ]; then
  git status --short >&2
  fail "工作区不干净（有未提交改动）；请先提交后再上传（upload.sh 以 HEAD 内容打包）"
fi
[ -f "$DEPLOY_ENV" ] || fail "缺少 ${DEPLOY_ENV}：请从 deploy/deploy.env.example 复制并填写"
[ -d "$REPO_ROOT/frontend/dist" ] || fail "缺少 frontend/dist：请先在 Mac 上 cd frontend && npm run build"
[ -f "$REPO_ROOT/frontend/dist/index.html" ] || fail "frontend/dist/index.html 不存在，请先构建前端"

# shellcheck source=/dev/null
source "$DEPLOY_ENV"
set +u
[ -n "$DEPLOY_HOST" ] || fail "deploy/deploy.env 中 DEPLOY_HOST 不能为空"
[ -n "$DEPLOY_SSH_USER" ] || fail "deploy/deploy.env 中 DEPLOY_SSH_USER 不能为空（SSH/发布固定用 root）"
[ -n "$DEPLOY_USER" ] || fail "deploy/deploy.env 中 DEPLOY_USER 不能为空（应用服务用户）"
[ -n "$WEB_PORT" ] || fail "deploy/deploy.env 中 WEB_PORT 不能为空"
set -u
case "$DEPLOY_SSH_USER" in
  *[!a-zA-Z0-9._-]*) fail "DEPLOY_SSH_USER 名称包含非法字符：$DEPLOY_SSH_USER" ;;
esac
command -v rsync >/dev/null 2>&1 || fail "未找到 rsync（macOS 一般自带）"

REMOTE="$DEPLOY_SSH_USER@$DEPLOY_HOST"
ssh_run() {
  ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "$REMOTE" "$@"
}

log "检查服务器 rsync（${REMOTE}）"
if ! ssh_run "command -v rsync >/dev/null 2>&1"; then
  log "服务器缺少 rsync，正在安装：dnf install -y rsync"
  ssh_run "dnf install -y rsync" || true
  if ! ssh_run "command -v rsync >/dev/null 2>&1"; then
    fail "服务器缺少 rsync，自动安装失败；请以 root 在服务器执行 dnf install -y rsync 后重试"
  fi
  log "服务器 rsync 安装完成"
else
  log "服务器 rsync 已安装"
fi

STAGING="$(mktemp -d)"
log "staging：$STAGING"
git archive --format=tar HEAD | tar -x -C "$STAGING"
mkdir -p "$STAGING/frontend"
cp -a "$REPO_ROOT/frontend/dist" "$STAGING/frontend/dist"
mkdir -p "$STAGING/deploy"
cp -a "$DEPLOY_ENV" "$STAGING/deploy/deploy.env"

FILE_COUNT="$(wc -l < "$MANIFEST" | tr -d ' ')"
log "上传清单：$FILE_COUNT 个文件（git tracked + frontend/dist + deploy/deploy.env）"
rsync -az --delete --exclude '.env' "$STAGING/" "$REMOTE:$REMOTE_APP/"
log "上传完成：$REMOTE:${REMOTE_APP}（应用服务用户：${DEPLOY_USER}）"
