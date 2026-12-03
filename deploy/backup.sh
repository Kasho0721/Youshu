#!/usr/bin/env bash
# 每日备份：SQLite app.db + uploads 目录（由 xiaoqi-backup.timer 触发，也可手动运行）
# 说明：只使用固定路径，不依赖 deploy.env（夜间备份不应受无关配置影响）。
# 幂等：同一天重复运行会覆盖当天备份；只保留最近 7 份每日备份。
set -euo pipefail

# APP_DIR 可由环境覆盖；默认与 systemd/release 的部署目录一致
APP_DIR="${APP_DIR:-/srv/xiaoqi/app}"
DATA_DIR="/srv/xiaoqi/data"
BACKUP_DIR="/srv/xiaoqi/backups"
DB_FILE="$DATA_DIR/app.db"
UPLOADS_DIR="$DATA_DIR/uploads"
KEEP=7
STAMP="$(date +%Y%m%d)"

log() { printf '[backup] %s\n' "$*"; }
fail() { printf '[backup][错误] %s\n' "$*" >&2; exit 1; }

if [ ! -f "$DB_FILE" ]; then
  fail "数据库不存在：$DB_FILE"
fi
command -v sqlite3 >/dev/null 2>&1 || fail "未找到 sqlite3，请先运行 deploy/bootstrap.sh 安装 sqlite"
mkdir -p "$BACKUP_DIR"

log "备份 SQLite：$DB_FILE"
TMP_DB="$BACKUP_DIR/.app-$STAMP.db.tmp"
rm -f "$TMP_DB"
sqlite3 "$DB_FILE" ".backup '$TMP_DB'"
mv -f "$TMP_DB" "$BACKUP_DIR/app-$STAMP.db"
log "SQLite 备份完成：$BACKUP_DIR/app-$STAMP.db"

if [ -d "$UPLOADS_DIR" ]; then
  log "打包上传文件：$UPLOADS_DIR"
  TMP_TAR="$BACKUP_DIR/.uploads-$STAMP.tar.gz.tmp"
  rm -f "$TMP_TAR"
  tar -czf "$TMP_TAR" -C "$DATA_DIR" uploads
  mv -f "$TMP_TAR" "$BACKUP_DIR/uploads-$STAMP.tar.gz"
  log "上传文件备份完成：$BACKUP_DIR/uploads-$STAMP.tar.gz"
else
  log "[跳过] uploads 目录不存在：$UPLOADS_DIR"
fi

prune() {
  pattern="$1"
  find "$BACKUP_DIR" -maxdepth 1 -type f -name "$pattern" -printf '%T@ %p\n' 2>/dev/null | sort -rn | tail -n +$((KEEP + 1)) | cut -d' ' -f2- | while IFS= read -r old_file; do
    [ -n "$old_file" ] || continue
    rm -f "$old_file"
    log "删除过期备份：$old_file"
  done
}
prune 'app-*.db'
prune 'uploads-*.tar.gz'

# 清理超过 7 天且没有任何账目引用的发票文件（原件 + sidecar + InvoiceFile 行）。
# 清理失败只告警：备份已经完成，不应因为附带清理失败而让备份任务报错。
if [ -x "/srv/xiaoqi/venv/bin/python" ] && [ -f "$APP_DIR/backend/scripts/cleanup_uploads.py" ]; then
  log "清理超过 7 天未入账的发票文件"
  if "/srv/xiaoqi/venv/bin/python" "$APP_DIR/backend/scripts/cleanup_uploads.py" --db "$DB_FILE" --uploads-dir "$UPLOADS_DIR" --days 7; then
    log "未入账发票文件清理完成"
  else
    log "[警告] 未入账发票文件清理失败（备份已完成，不影响本次备份）"
  fi
else
  log "[跳过] 未找到 venv python 或 cleanup_uploads.py，跳过未入账文件清理"
fi
log "完成（保留最近 $KEEP 份每日备份）"
