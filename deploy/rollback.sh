#!/usr/bin/env bash
# 回滚到上一版：在 Mac 上运行 bash deploy/rollback.sh
# SSH 用 DEPLOY_SSH_USER（root）密钥登录；应用进程只以 DEPLOY_USER 运行。
# 业务 .env 在 /srv/xiaoqi/config/xiaoqi.env，回滚不复制/移动/修改它。
# 服务器上 app.prev <-> app 切换；若两版 requirements.lock 不同，先以应用用户身份同步回滚版本的依赖；
# 然后重启并做健康检查（要求 status=ok）；失败自动恢复原状。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_ENV="$SCRIPT_DIR/deploy.env"

log() { printf '[rollback] %s\n' "$*"; }
fail() { printf '[rollback][错误] %s\n' "$*" >&2; exit 1; }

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
set -u
case "$WEB_PORT" in
  *[!0-9]*) fail "WEB_PORT 必须是数字（当前：${WEB_PORT}）" ;;
esac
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

log "检查服务器上的 app.prev"
if ! ssh_run "test -d /srv/xiaoqi/app.prev"; then
  fail "服务器上没有 /srv/xiaoqi/app.prev，无法回滚（首次发布前没有历史版本）"
fi

log "检查两版依赖锁（回滚版本 vs 当前版本）"
TARGET_LOCK_SHA="$(ssh_run "sha256sum /srv/xiaoqi/app.prev/backend/requirements.lock 2>/dev/null | cut -d' ' -f1" || true)"
CURRENT_LOCK_SHA="$(ssh_run "sha256sum /srv/xiaoqi/app/backend/requirements.lock 2>/dev/null | cut -d' ' -f1" || true)"
if [ -n "$TARGET_LOCK_SHA" ] && [ "$TARGET_LOCK_SHA" != "$CURRENT_LOCK_SHA" ]; then
  log "依赖锁不同：restart 前用回滚版本的 lock 以 $DEPLOY_USER 身份执行 uv pip sync"
  DEPLOY_HOME="$(ssh_run "getent passwd $DEPLOY_USER | cut -d: -f6")"
  [ -n "$DEPLOY_HOME" ] || fail "无法获取服务器上 $DEPLOY_USER 的家目录"
  REMOTE_UV="$DEPLOY_HOME/.local/bin/uv"
  ssh_run "test -x $REMOTE_UV" || fail "服务器上未找到 uv：${REMOTE_UV}（请先运行 deploy/bootstrap.sh）"
  ssh_run "runuser -u $DEPLOY_USER -- env HOME=$DEPLOY_HOME $REMOTE_UV pip sync /srv/xiaoqi/app.prev/backend/requirements.lock --python /srv/xiaoqi/venv/bin/python" || fail "回滚依赖同步失败（uv pip sync），未执行切换"
else
  log "两版依赖锁一致，跳过 uv pip sync"
fi

log "服务器上切换 app.prev <-> app 并重启（SSH 用户 ${DEPLOY_SSH_USER}）"
ssh_run bash -s <<'REMOTE_SCRIPT'
set -e
cd /srv/xiaoqi
rm -rf app.rollback-backup
mv app app.rollback-backup
mv app.prev app
if ! systemctl restart xiaoqi; then
  echo '[rollback][错误] 重启失败，恢复原版本' >&2
  mv app app.prev
  mv app.rollback-backup app
  systemctl restart xiaoqi || true
  exit 1
fi
READY=0
for i in $(seq 1 30); do
  if curl -fsS --max-time 3 http://127.0.0.1:8000/api/health 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
    READY=1
    break
  fi
  sleep 1
done
if [ "$READY" -ne 1 ]; then
  echo '[rollback][错误] 回滚后健康检查失败（status 不是 ok），自动恢复原版本' >&2
  mv app app.prev
  mv app.rollback-backup app
  systemctl restart xiaoqi || true
  exit 1
fi
mv app.rollback-backup app.prev
echo '[rollback] 已回滚并保留被替换版本为 app.prev'
REMOTE_SCRIPT

log "从本机做公网健康检查（要求 status=ok）"
HEALTH_BODY="$(curl -fsS --max-time 10 "http://$DEPLOY_HOST:$WEB_PORT/api/health" || true)"
if ! printf '%s' "$HEALTH_BODY" | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
  fail "回滚后公网健康检查失败：[$HEALTH_BODY]"
fi
log "PASS：已回滚到上一版，站点 http://$DEPLOY_HOST:$WEB_PORT/"
