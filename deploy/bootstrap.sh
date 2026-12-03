#!/usr/bin/env bash
# 小企有数服务器初始化脚本（D11 Part A2）
# 在服务器上以 root 运行：bash /srv/xiaoqi/app/deploy/bootstrap.sh
# 部署模型：SSH/发布用 root（DEPLOY_SSH_USER=root）；应用进程只以 DEPLOY_USER 运行（无 SSH、无 sudo）。
# 幂等：已完成的步骤会打印 [跳过]，可以安全重复执行。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# runuser 会继承当前目录；uv 启动时读取当前目录的 uv.toml，从 /root 运行会因应用用户无权读取而失败
cd /
DEPLOY_ENV="$SCRIPT_DIR/deploy.env"

APP_DIR="/srv/xiaoqi/app"
VENV_DIR="/srv/xiaoqi/venv"
DATA_DIR="/srv/xiaoqi/data"
BACKUP_DIR="/srv/xiaoqi/backups"
CONFIG_DIR="/srv/xiaoqi/config"
CONFIG_ENV="$CONFIG_DIR/xiaoqi.env"
UNIT_DIR="/etc/systemd/system"
UV_VERSION="0.13.0"
PYTHON_VERSION="3.15"
EXPECTED_PYTHON="3.15.0"
# PyPI 镜像（国内服务器默认用阿里云；设为空字符串则使用官方 PyPI）
PYPI_MIRROR="https://mirrors.aliyun.com/pypi/simple/"

log() { printf '[bootstrap] %s\n' "$*"; }
skip() { printf '[bootstrap][跳过] %s\n' "$*"; }
fail() { printf '[bootstrap][错误] %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" -ne 0 ]; then
  fail "需要 root 权限运行：sudo bash $SCRIPT_DIR/bootstrap.sh"
fi
if [ ! -f "$DEPLOY_ENV" ]; then
  fail "缺少 ${DEPLOY_ENV}：请从 deploy/deploy.env.example 复制并填写 DEPLOY_HOST / DEPLOY_USER / WEB_PORT"
fi
# shellcheck source=/dev/null
source "$DEPLOY_ENV"

set +u
[ -n "$DEPLOY_HOST" ] || fail "deploy/deploy.env 中 DEPLOY_HOST 不能为空"
[ -n "$DEPLOY_USER" ] || fail "deploy/deploy.env 中 DEPLOY_USER 不能为空"
[ -n "$WEB_PORT" ] || fail "deploy/deploy.env 中 WEB_PORT 不能为空"
# 旧站点配置名是可选变量；未配置时置空（不打印真实值）
LEGACY_NGINX_CONF="$LEGACY_NGINX_CONF"
# 产品官网端口是可选变量；留空则不安装官网站点
SITE_PORT="$SITE_PORT"
set -u

case "$WEB_PORT" in
  *[!0-9]*) fail "WEB_PORT 必须是数字（当前：${WEB_PORT}）" ;;
esac
if [ "$WEB_PORT" -lt 1 ] || [ "$WEB_PORT" -gt 65535 ]; then
  fail "WEB_PORT 必须在 1-65535 之间（当前：${WEB_PORT}）"
fi
case "$WEB_PORT" in
  6000|6665|6666|6667|6668|6669|10080)
    fail "WEB_PORT=$WEB_PORT 是浏览器禁止访问的端口，请在 deploy/deploy.env 换一个"
    ;;
esac

if [ -n "$SITE_PORT" ]; then
  case "$SITE_PORT" in
    *[!0-9]*) fail "SITE_PORT 必须是数字（当前：${SITE_PORT}）" ;;
  esac
  if [ "$SITE_PORT" -lt 1 ] || [ "$SITE_PORT" -gt 65535 ]; then
    fail "SITE_PORT 必须在 1-65535 之间（当前：${SITE_PORT}）"
  fi
  case "$SITE_PORT" in
    6000|6665|6666|6667|6668|6669|10080)
      fail "SITE_PORT=$SITE_PORT 是浏览器禁止访问的端口，请在 deploy/deploy.env 换一个"
      ;;
  esac
  if [ "$SITE_PORT" = "$WEB_PORT" ] || [ "$SITE_PORT" = "8000" ]; then
    fail "SITE_PORT 不能与 WEB_PORT 或后端端口 8000 相同（当前：${SITE_PORT}）"
  fi
fi

if [ "$DEPLOY_USER" = "root" ]; then
  fail "DEPLOY_USER 必须是应用服务用户，不能是 root（DEPLOY_SSH_USER=root 仅用于 SSH/发布）"
fi
case "$DEPLOY_USER" in
  *[!a-zA-Z0-9._-]*) fail "DEPLOY_USER 名称包含非法字符：$DEPLOY_USER" ;;
esac
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  fail "应用服务用户 $DEPLOY_USER 不存在：请先按 D11 Part B 在服务器上创建（该用户不需要 SSH key，也不需要 sudo）"
fi
DEPLOY_HOME="$(getent passwd "$DEPLOY_USER" | cut -d: -f6)"
[ -n "$DEPLOY_HOME" ] || fail "无法获取应用服务用户 $DEPLOY_USER 的家目录"

if [ ! -d "$APP_DIR/backend" ]; then
  fail "代码目录不存在：$APP_DIR/backend。请先把仓库上传到 $APP_DIR 再运行本脚本"
fi
if [ ! -f "$APP_DIR/backend/requirements.lock" ]; then
  fail "缺少 $APP_DIR/backend/requirements.lock（需要 D11-A1 生成的锁定文件）"
fi
if [ ! -f "$APP_DIR/backend/.env.example" ]; then
  fail "缺少 $APP_DIR/backend/.env.example"
fi

log "检查 swap"
if [ -e /swapfile ] || grep -q '^/swapfile' /proc/swaps 2>/dev/null || [ -n "$(swapon --show 2>/dev/null || true)" ]; then
  skip "系统已有 swap，不再创建 /swapfile"
else
  log "创建 2GB swapfile /swapfile（防 OOM 峰值）"
  if ! fallocate -l 2G /swapfile 2>/dev/null; then
    dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  fi
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    printf '/swapfile none swap sw 0 0\n' >> /etc/fstab
  fi
  log "swap 已启用并写入 /etc/fstab"
fi

log "安装系统依赖 nginx / tmux / sqlite / curl / rsync（已安装会跳过）"
if ! dnf install -y nginx tmux sqlite curl rsync >/dev/null; then
  fail "dnf 安装 nginx/tmux/sqlite/curl/rsync 失败，请检查网络与 dnf 源"
fi

log "修正代码目录读权限（应用用户 $DEPLOY_USER 与 nginx 需要可读）"
chmod -R a+rX "$APP_DIR"

UV_BIN="$DEPLOY_HOME/.local/bin/uv"
if [ -x "$UV_BIN" ] && "$UV_BIN" --version 2>/dev/null | grep -q "uv $UV_VERSION"; then
  skip "uv $UV_VERSION 已安装：$UV_BIN"
else
  log "为应用服务用户 $DEPLOY_USER 安装固定版本 uv ${UV_VERSION}（官方 installer）"
  if ! runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" bash -lc "curl -LsSf https://astral.sh/uv/$UV_VERSION/install.sh | sh"; then
    fail "uv 安装失败，请检查服务器网络（能否访问 astral.sh）"
  fi
  [ -x "$UV_BIN" ] || fail "uv 安装后未找到可执行文件：$UV_BIN"
fi

if [ -n "$PYPI_MIRROR" ]; then
  UV_CONFIG_DIR="$DEPLOY_HOME/.config/uv"
  UV_CONFIG_FILE="$UV_CONFIG_DIR/uv.toml"
  TMP_UV_TOML="$(mktemp)"
  cat > "$TMP_UV_TOML" <<EOF
[[index]]
url = "$PYPI_MIRROR"
default = true
EOF
  mkdir -p "$UV_CONFIG_DIR"
  chown -R "$DEPLOY_USER":"$DEPLOY_USER" "$DEPLOY_HOME/.config"
  if [ -f "$UV_CONFIG_FILE" ] && cmp -s "$TMP_UV_TOML" "$UV_CONFIG_FILE"; then
    skip "uv PyPI 镜像配置已是最新：$UV_CONFIG_FILE"
    rm -f "$TMP_UV_TOML"
  else
    if [ -f "$UV_CONFIG_FILE" ]; then
      UV_CONFIG_BACKUP="$UV_CONFIG_FILE.bak-$(date +%Y%m%d%H%M%S)"
      cp -a "$UV_CONFIG_FILE" "$UV_CONFIG_BACKUP"
      log "已备份旧 uv 配置：$UV_CONFIG_BACKUP"
    fi
    install -m 0644 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$TMP_UV_TOML" "$UV_CONFIG_FILE"
    rm -f "$TMP_UV_TOML"
    log "已写入 uv PyPI 镜像配置：${UV_CONFIG_FILE}（${PYPI_MIRROR}）"
  fi
else
  log "PYPI_MIRROR 为空，使用官方 PyPI（不写 uv 配置）"
fi

log "安装 Python ${PYTHON_VERSION}（uv python install，用户 ${DEPLOY_USER}）"
if ! runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" "$UV_BIN" python install "$PYTHON_VERSION"; then
  fail "uv python install $PYTHON_VERSION 失败，请检查网络"
fi
PYTHON_BIN="$(runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" "$UV_BIN" python find "$PYTHON_VERSION" 2>/dev/null | head -n 1)"
[ -n "$PYTHON_BIN" ] || fail "未找到 uv 安装的 Python $PYTHON_VERSION"
ACTUAL_VERSION="$("$PYTHON_BIN" --version 2>&1)"
log "python --version -> $ACTUAL_VERSION"
if [ "$ACTUAL_VERSION" != "Python $EXPECTED_PYTHON" ]; then
  fail "Python 版本必须是 ${EXPECTED_PYTHON}，实际是 ${ACTUAL_VERSION}（uv 可能装了 3.15 预览版，请调整 UV_VERSION 或 uv 版本）"
fi

# /srv/xiaoqi 属于 root，先由 root 创建 venv 目录并交给应用服务用户；
# install -d 幂等：已有有效 venv 时不会改动其中内容
log "准备虚拟环境目录 ${VENV_DIR}（owner ${DEPLOY_USER}）"
install -d -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$VENV_DIR"
if [ -x "$VENV_DIR/bin/python" ]; then
  skip "虚拟环境已存在：$VENV_DIR"
else
  log "创建虚拟环境 ${VENV_DIR}（Python ${PYTHON_VERSION}，owner ${DEPLOY_USER}）"
  if ! runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" "$UV_BIN" venv "$VENV_DIR" --python "$PYTHON_VERSION"; then
    fail "uv venv 创建失败：$VENV_DIR 已存在但不是有效虚拟环境（可能非空）。脚本不会自动删除现有目录，请人工确认后清空该目录再重跑 bootstrap"
  fi
fi
# 兼容旧安装：venv 若曾属其他用户，交给应用服务用户
chown -R "$DEPLOY_USER":"$DEPLOY_USER" "$VENV_DIR"
VENV_PY="$VENV_DIR/bin/python"
VENV_VERSION="$("$VENV_PY" --version 2>&1)"
if [ "$VENV_VERSION" != "Python $EXPECTED_PYTHON" ]; then
  fail "虚拟环境 Python 版本必须是 ${EXPECTED_PYTHON}，实际是 $VENV_VERSION"
fi

log "同步生产依赖：uv pip sync $APP_DIR/backend/requirements.lock（用户 ${DEPLOY_USER}）"
if ! runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" VIRTUAL_ENV="$VENV_DIR" "$UV_BIN" pip sync "$APP_DIR/backend/requirements.lock"; then
  fail "uv pip sync 失败：请检查 Linux 上是否有可用 wheel；必要时按 D11 Part C 回退 Python 3.11（requirements-py311.lock）"
fi

log "创建数据/上传/备份目录并归属应用服务用户 $DEPLOY_USER"
mkdir -p "$DATA_DIR" "$DATA_DIR/uploads" "$BACKUP_DIR"
chown -R "$DEPLOY_USER":"$DEPLOY_USER" "$DATA_DIR" "$BACKUP_DIR"
# 数据目录只允许应用服务用户进入；已有数据库/备份文件收紧为 600（owner 保持不变）
chmod 700 "$DATA_DIR" "$BACKUP_DIR"
find "$DATA_DIR" "$BACKUP_DIR" -maxdepth 1 -type f -name '*.db' -exec chmod 600 {} +
log "数据目录：$DATA_DIR / ${BACKUP_DIR}（owner ${DEPLOY_USER}，目录 700，已有 .db 文件 600）"

log "安装 nginx 站点配置：listen $WEB_PORT"
TMP_CONF="$(mktemp)"
sed "s/__WEB_PORT__/$WEB_PORT/g" "$SCRIPT_DIR/nginx/xiaoqi.conf" > "$TMP_CONF"
if grep -q '__WEB_PORT__' "$TMP_CONF"; then
  rm -f "$TMP_CONF"
  fail "nginx 模板占位符 __WEB_PORT__ 替换失败"
fi
install -m 0644 "$TMP_CONF" /etc/nginx/conf.d/xiaoqi.conf
rm -f "$TMP_CONF"

if [ -n "$SITE_PORT" ]; then
  log "安装产品官网站点配置：listen ${SITE_PORT}（/go/ 跳转到 App 端口 ${WEB_PORT}）"
  TMP_SITE_CONF="$(mktemp)"
  sed -e "s/__SITE_PORT__/$SITE_PORT/g" -e "s/__WEB_PORT__/$WEB_PORT/g" \
    "$SCRIPT_DIR/nginx/xiaoqi-site.conf" > "$TMP_SITE_CONF"
  if grep -q '__SITE_PORT__\|__WEB_PORT__' "$TMP_SITE_CONF"; then
    rm -f "$TMP_SITE_CONF"
    fail "官网 nginx 模板占位符替换失败"
  fi
  install -m 0644 "$TMP_SITE_CONF" /etc/nginx/conf.d/xiaoqi-site.conf
  rm -f "$TMP_SITE_CONF"
elif [ -f /etc/nginx/conf.d/xiaoqi-site.conf ]; then
  rm -f /etc/nginx/conf.d/xiaoqi-site.conf
  log "SITE_PORT 为空：已移除产品官网站点配置"
else
  skip "未配置 SITE_PORT，跳过产品官网站点"
fi

log "处理旧站点配置（LEGACY_NGINX_CONF 为空则跳过；只改名禁用，绝不删除）"
if [ -z "$LEGACY_NGINX_CONF" ]; then
  skip "未配置 LEGACY_NGINX_CONF，跳过旧站点配置处理"
else
  case "$LEGACY_NGINX_CONF" in
    */*) fail "LEGACY_NGINX_CONF 不能包含路径分隔符（只能是 /etc/nginx/conf.d/ 下的文件名）" ;;
  esac
  case "$LEGACY_NGINX_CONF" in
    *.conf) ;;
    *) fail "LEGACY_NGINX_CONF 必须以 .conf 结尾" ;;
  esac
  if [ "$LEGACY_NGINX_CONF" = "xiaoqi.conf" ]; then
    fail "LEGACY_NGINX_CONF 不能指向本站配置 xiaoqi.conf"
  fi
  LEGACY_PATH="/etc/nginx/conf.d/$LEGACY_NGINX_CONF"
  if [ -f "$LEGACY_PATH" ]; then
    STAMP="$(date +%Y%m%d)"
    LEGACY_TARGET="$LEGACY_PATH.disabled-$STAMP"
    if [ -e "$LEGACY_TARGET" ]; then
      skip "旧站点配置今天已禁用：$LEGACY_TARGET"
    else
      mv "$LEGACY_PATH" "$LEGACY_TARGET"
      log "已禁用旧站点配置（重命名为 ${LEGACY_TARGET}，未删除）"
    fi
  else
    if ls "/etc/nginx/conf.d/$LEGACY_NGINX_CONF.disabled-"* >/dev/null 2>&1; then
      skip "旧站点配置已处于禁用状态"
    else
      skip "未发现旧站点配置文件：$LEGACY_PATH"
    fi
  fi
fi

log "安装 systemd 服务（User=${DEPLOY_USER}，替换 __DEPLOY_USER__ 占位符）、备份与夜间复核定时器"
for unit in xiaoqi.service xiaoqi-backup.service xiaoqi-review.service; do
  TMP_UNIT="$(mktemp)"
  sed "s/__DEPLOY_USER__/$DEPLOY_USER/g" "$SCRIPT_DIR/systemd/$unit" > "$TMP_UNIT"
  if grep -q '__DEPLOY_USER__' "$TMP_UNIT"; then
    rm -f "$TMP_UNIT"
    fail "systemd unit $unit 的 __DEPLOY_USER__ 占位符替换失败"
  fi
  install -m 0644 "$TMP_UNIT" "$UNIT_DIR/$unit"
  rm -f "$TMP_UNIT"
done
for timer in xiaoqi-backup.timer xiaoqi-review.timer; do
  install -m 0644 "$SCRIPT_DIR/systemd/$timer" "$UNIT_DIR/$timer"
done
systemctl daemon-reload

log "配置目录 ${CONFIG_DIR}（700 root:root，业务 .env 不再放在 app 目录内）"
mkdir -p "$CONFIG_DIR"
chown root:root "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"

APP_LEGACY_ENV="$APP_DIR/backend/.env"
if [ -f "$CONFIG_ENV" ]; then
  skip "$CONFIG_ENV 已存在，保留现有配置（含 QWEN_API_KEY）"
elif [ -f "$APP_LEGACY_ENV" ]; then
  log "一次性迁移：把 app/backend/.env 移到 ${CONFIG_ENV}（不覆盖已有文件）"
  mv "$APP_LEGACY_ENV" "$CONFIG_ENV"
else
  log "生成 ${CONFIG_ENV}：新 JWT_SECRET，QWEN_API_KEY 留空待用户填写"
  JWT_SECRET="$(runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" "$VENV_PY" -c 'import secrets; print(secrets.token_hex(32))')"
  cp "$APP_DIR/backend/.env.example" "$CONFIG_ENV"
  if grep -q '^JWT_SECRET=' "$CONFIG_ENV"; then
    sed -i "s/^JWT_SECRET=.*/JWT_SECRET=$JWT_SECRET/" "$CONFIG_ENV"
  else
    printf 'JWT_SECRET=%s\n' "$JWT_SECRET" >> "$CONFIG_ENV"
  fi
  if grep -q '^QWEN_API_KEY=' "$CONFIG_ENV"; then
    sed -i 's/^QWEN_API_KEY=.*/QWEN_API_KEY=/' "$CONFIG_ENV"
  else
    printf 'QWEN_API_KEY=\n' >> "$CONFIG_ENV"
  fi
  # DB_URL / UPLOADS_DIR 由 systemd 的 Environment= 固定为 /srv/xiaoqi/data；
  # 删除 .env 中的同名变量，避免 EnvironmentFile 覆盖 systemd 设置
  sed -i '/^DB_URL=/d' "$CONFIG_ENV" || true
  sed -i '/^UPLOADS_DIR=/d' "$CONFIG_ENV" || true
fi
# 已迁移/已存在时清理 app 目录内残留 .env（密钥只留在 config 目录）
if [ -f "$APP_LEGACY_ENV" ]; then
  rm -f "$APP_LEGACY_ENV"
  log "已删除 app/backend/.env（配置统一放 ${CONFIG_ENV}）"
fi
chown root:root "$CONFIG_ENV"
chmod 600 "$CONFIG_ENV"
log "${CONFIG_ENV}：chmod 600，owner root:root"

log "清理历史版本目录中的 .env 残留（app.prev / app.rollback-backup）"
for leftover in "$APP_DIR.prev/backend/.env" "$APP_DIR.rollback-backup/backend/.env"; do
  if [ -f "$leftover" ]; then
    rm -f "$leftover"
    log "已删除历史版本中的 .env 残留"
  fi
done

log "校验并加载 nginx 配置"
if ! nginx -t; then
  fail "nginx -t 失败，请检查 /etc/nginx/conf.d/xiaoqi.conf 与 xiaoqi-site.conf"
fi
if systemctl is-active --quiet nginx; then
  systemctl reload nginx
  log "nginx 已在运行，已 reload 新配置"
else
  systemctl enable --now nginx
  log "nginx 未运行，已启用并启动"
fi

log "启动后端服务 xiaoqi.service（User=${DEPLOY_USER}）"
systemctl enable xiaoqi.service
if ! systemctl restart xiaoqi.service; then
  systemctl status --no-pager -l xiaoqi.service || true
  fail "xiaoqi.service 启动失败，请查看 journalctl -u xiaoqi -n 100"
fi

log "启用每日备份定时器 xiaoqi-backup.timer 与夜间复核定时器 xiaoqi-review.timer（User=${DEPLOY_USER}）"
systemctl enable --now xiaoqi-backup.timer
systemctl enable --now xiaoqi-review.timer

log "等待后端健康检查 http://127.0.0.1:8000/api/health"
READY=0
for i in $(seq 1 30); do
  if curl -fsS --max-time 3 http://127.0.0.1:8000/api/health 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
    READY=1
    break
  fi
  sleep 1
done
if [ "$READY" -ne 1 ]; then
  systemctl status --no-pager -l xiaoqi.service || true
  fail "后端 30 秒内未通过健康检查，请查看 journalctl -u xiaoqi -n 100"
fi

log "完成。应用服务用户：${DEPLOY_USER}；站点：http://$DEPLOY_HOST:$WEB_PORT/（请确认安全组已放行 ${WEB_PORT}）"
log "下一步：把 QWEN_API_KEY 填入 ${CONFIG_ENV}，然后 systemctl restart xiaoqi"
