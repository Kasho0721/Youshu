#!/usr/bin/env bash
# 一键发布：在 Mac 上运行（仓库任意位置）bash deploy/release.sh
# 部署模型：SSH/rsync/远程命令一律用 DEPLOY_SSH_USER（root）密钥登录；
#           应用进程只以 DEPLOY_USER 运行；业务 .env 在 /srv/xiaoqi/config/xiaoqi.env，发布不碰它。
# 流程：git 清洁检查 -> 本地 pytest -> 本地 npm build -> 保留 app.prev -> upload.sh -> 权限/归属 -> 依赖同步 -> 重启 -> 冒烟
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DEPLOY_ENV="$SCRIPT_DIR/deploy.env"
REMOTE_APP="/srv/xiaoqi/app"

log() { printf '[release] %s\n' "$*"; }
fail() { printf '[release][错误] %s\n' "$*" >&2; exit 1; }

if [ ! -f "$DEPLOY_ENV" ]; then
  fail "缺少 ${DEPLOY_ENV}：请从 deploy/deploy.env.example 复制并填写 DEPLOY_HOST / DEPLOY_SSH_USER / DEPLOY_USER / WEB_PORT"
fi
# shellcheck source=/dev/null
source "$DEPLOY_ENV"
set +u
[ -n "$DEPLOY_HOST" ] || fail "deploy/deploy.env 中 DEPLOY_HOST 不能为空"
[ -n "$DEPLOY_SSH_USER" ] || fail "deploy/deploy.env 中 DEPLOY_SSH_USER 不能为空（SSH/发布固定用 root）"
[ -n "$DEPLOY_USER" ] || fail "deploy/deploy.env 中 DEPLOY_USER 不能为空（应用服务用户）"
[ -n "$WEB_PORT" ] || fail "deploy/deploy.env 中 WEB_PORT 不能为空"
# 产品官网端口可选；留空则不做官网冒烟
SITE_PORT="$SITE_PORT"
set -u
case "$WEB_PORT" in
  *[!0-9]*) fail "WEB_PORT 必须是数字（当前：${WEB_PORT}）" ;;
esac
if [ "$WEB_PORT" -lt 1 ] || [ "$WEB_PORT" -gt 65535 ]; then
  fail "WEB_PORT 必须在 1-65535 之间（当前：${WEB_PORT}）"
fi
case "$DEPLOY_SSH_USER" in
  *[!a-zA-Z0-9._-]*) fail "DEPLOY_SSH_USER 名称包含非法字符：$DEPLOY_SSH_USER" ;;
esac
case "$DEPLOY_USER" in
  *[!a-zA-Z0-9._-]*) fail "DEPLOY_USER 名称包含非法字符：$DEPLOY_USER" ;;
esac

REMOTE="$DEPLOY_SSH_USER@$DEPLOY_HOST"
ssh_run() {
  ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "$REMOTE" "$@"
}

command -v curl >/dev/null || fail "未找到 curl"

log "检查 SSH 连通性：$REMOTE"
ssh_run "true" || fail "无法以 $DEPLOY_SSH_USER 登录 ${DEPLOY_HOST}（检查密钥与安全组 22）"

log "检查 git 工作区必须干净"
cd "$REPO_ROOT"
if [ -n "$(git status --porcelain)" ]; then
  git status --short >&2
  fail "工作区不干净（有未提交改动），请先提交后再发布"
fi
COMMIT="$(git rev-parse --short HEAD)"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
log "准备发布 commit ${COMMIT}（分支 ${BRANCH}）"

log "本地后端测试：cd backend && .venv/bin/pytest -q"
(cd "$REPO_ROOT/backend" && .venv/bin/pytest -q)

log "本地前端构建：cd frontend && npm run build"
(cd "$REPO_ROOT/frontend" && npm run build)

LOCAL_LOCK="$REPO_ROOT/backend/requirements.lock"
[ -f "$LOCAL_LOCK" ] || fail "缺少 backend/requirements.lock（由 D11-A1 生成）"

log "在服务器保留上一版到 $REMOTE_APP.prev"
ssh_run "if [ -d $REMOTE_APP ]; then rm -rf $REMOTE_APP.prev; cp -a $REMOTE_APP $REMOTE_APP.prev; echo '[release] 已保留 app.prev'; else echo '[release] 首次部署：跳过 app.prev'; fi"

log "上传：deploy/upload.sh（仅 git tracked + frontend/dist + deploy/deploy.env）"
bash "$SCRIPT_DIR/upload.sh"

log "修正代码读权限与数据目录归属（应用用户 ${DEPLOY_USER}；不触碰任何 .env）"
ssh_run "chmod -R a+rX $REMOTE_APP && chown -R $DEPLOY_USER:$DEPLOY_USER /srv/xiaoqi/data /srv/xiaoqi/backups"

log "比较 requirements.lock（仅变化时远程 uv pip sync）"
OLD_SHA="$(ssh_run "sha256sum $REMOTE_APP.prev/backend/requirements.lock 2>/dev/null | cut -d' ' -f1" || true)"
NEW_SHA="$(ssh_run "sha256sum $REMOTE_APP/backend/requirements.lock 2>/dev/null | cut -d' ' -f1" || true)"
if [ -n "$NEW_SHA" ] && [ "$OLD_SHA" != "$NEW_SHA" ]; then
  log "依赖有变化，以 $DEPLOY_USER 身份远程 uv pip sync"
  DEPLOY_HOME="$(ssh_run "getent passwd $DEPLOY_USER | cut -d: -f6")"
  [ -n "$DEPLOY_HOME" ] || fail "无法获取服务器上 $DEPLOY_USER 的家目录"
  REMOTE_UV="$DEPLOY_HOME/.local/bin/uv"
  ssh_run "test -x $REMOTE_UV" || fail "服务器上未找到 uv：${REMOTE_UV}（请先运行 deploy/bootstrap.sh）"
  # 先 cd 到应用用户可读的目录：否则 uv 会在 root 的工作目录 /root 里找 uv.toml 并因权限失败
  ssh_run "cd /srv/xiaoqi && runuser -u $DEPLOY_USER -- env HOME=$DEPLOY_HOME $REMOTE_UV pip sync $REMOTE_APP/backend/requirements.lock --python /srv/xiaoqi/venv/bin/python" || fail "远程 uv pip sync 失败，请检查服务器日志/网络"
else
  log "依赖未变化，跳过 uv pip sync"
fi

log "重启服务：systemctl restart xiaoqi（${DEPLOY_SSH_USER}）"
ssh_run "systemctl restart xiaoqi" || fail "远程重启失败：请确认 DEPLOY_SSH_USER 有权限（应为 root），参见 deploy/README.md"

# 健康检查在 Mac 上判断：远程只取回响应体，避免 SSH 命令里嵌套引号被外层 shell 吃掉
REMOTE_HEALTH_CMD='curl -fsS --max-time 3 http://127.0.0.1:8000/api/health'
HEALTH_OK_PATTERN='"status"[[:space:]]*:[[:space:]]*"ok"'
health_is_ok() {
  printf '%s' "$1" | grep -q "$HEALTH_OK_PATTERN"
}

log "等待服务器后端健康检查（要求 status=ok）"
READY=0
for i in $(seq 1 30); do
  BODY="$(ssh_run "$REMOTE_HEALTH_CMD" 2>/dev/null || true)"
  if health_is_ok "$BODY"; then
    READY=1
    break
  fi
  sleep 1
done
if [ "$READY" -ne 1 ]; then
  fail "后端 30 秒内未通过健康检查（status 不是 ok），请到服务器查看 journalctl -u xiaoqi -n 100"
fi

log "从本机冒烟：http://$DEPLOY_HOST:$WEB_PORT"
HEALTH_URL="http://$DEPLOY_HOST:$WEB_PORT/api/health"
ROOT_URL="http://$DEPLOY_HOST:$WEB_PORT/"
HEALTH_BODY="$(curl -fsS --max-time 10 "$HEALTH_URL" || true)"
if ! health_is_ok "$HEALTH_BODY"; then
  fail "健康检查失败：$HEALTH_URL 返回 [$HEALTH_BODY]"
fi
ROOT_HTML="$(curl -fsS --max-time 10 "$ROOT_URL" || true)"
if ! printf '%s' "$ROOT_HTML" | grep -q 'id="app"'; then
  fail "首页校验失败：$ROOT_URL 未返回应用 HTML"
fi

if [ -n "$SITE_PORT" ]; then
  SITE_URL="http://$DEPLOY_HOST:$SITE_PORT/"
  SITE_HTML="$(curl -fsS --max-time 10 "$SITE_URL" || true)"
  # 官网是可选站点：失败只警告，不影响 App 发布结果
  if printf '%s' "$SITE_HTML" | grep -q '月底之前'; then
    log "官网：$SITE_URL"
  else
    log "[警告] 官网未通过：${SITE_URL}（新端口需先在服务器重跑 bootstrap.sh，并在安全组放行）"
  fi
fi

log "PASS：commit $COMMIT 已发布并通过冒烟测试（应用服务用户 ${DEPLOY_USER}）"
log "站点：http://$DEPLOY_HOST:$WEB_PORT/"
