#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID != 0 || $# != 1 ]]; then
  echo '用法：在宝塔终端以 root 执行 bash 升级脚本 /完整路径/lexizx-baota-版本-bt.tar.gz' >&2
  exit 1
fi

cd -- "$(dirname -- "$1")"
archive=$(basename -- "$1")
[[ $archive == lexizx-baota-*-bt.tar.gz ]]
nginx=/www/server/nginx/sbin/nginx

sha256sum -c -- "$archive.sha256"
test -f /opt/lexizx/deploy/baota/install.sh
test -f /var/lib/lexizx/db.sqlite3
test -f /etc/lexizx.env
"$nginx" -t
source /etc/lexizx.env
owner=${WORD_OWNER_USERNAME:-${WORD_OWNER:-}}
if [[ "${WORD_DATA_DIR:-/var/lib/lexizx}" != /var/lib/lexizx || $owner != zx ]]; then
  echo '请先核对 /etc/lexizx.env 中的数据目录和最高管理员账号。现有服务仍在运行。' >&2
  exit 1
fi

staging=$(mktemp -d /opt/lexizx-upload.XXXXXX)
tar --no-same-owner -xzf "$archive" -C "$staging"
candidate="$staging/lexizx"
test -f "$candidate/deploy/baota/install.sh"
test -f "$candidate/data/hongbaoshu.json"
test -f "$candidate/accounts/migrations/0017_account_nickname.py"
test -f "$candidate/accounts/migrations/0020_account_presence.py"
test -f "$candidate/accounts/migrations/0021_sitestate_registration_open.py"
test -f "$candidate/words/migrations/0067_aimodel_desktop_remote_ref.py"
test -f "$candidate/words/migrations/0068_dailyarticle.py"
test -f "$candidate/words/templates/desktop_account.html"
test -f "$candidate/words/templates/daily_article.html"
test -f "$candidate/words/templates/partials/control_overview.html"
test -f "$candidate/words/static/js/presence.js"

snapshot=$(mktemp -d /opt/lexizx-backup.XXXXXX)
timer=lexizx-activity-prune.timer
timer_was_active=0
if systemctl is-active --quiet "$timer"; then
  timer_was_active=1
  systemctl stop "$timer"
fi
if systemctl is-active --quiet lexizx-activity-prune.service; then
  systemctl stop lexizx-activity-prune.service
fi
start_previous() {
  systemctl start lexizx
  if (( timer_was_active )); then systemctl start "$timer"; fi
}
systemctl stop lexizx
if ! cp -a -- /var/lib/lexizx /etc/lexizx.env "$snapshot/" ||
   ! test -f "$snapshot/lexizx/db.sqlite3" || ! test -f "$snapshot/lexizx.env"; then
  start_previous
  exit 1
fi
printf '数据备份目录 %s\n旧版代码目录 %s\n' "$snapshot" "$staging/previous"

if ! mv -- /opt/lexizx "$staging/previous"; then
  start_previous
  exit 1
fi
if ! mv -- "$candidate" /opt/lexizx; then
  mv -- "$staging/previous" /opt/lexizx
  start_previous
  exit 1
fi

cd /opt/lexizx
trap 'echo "升级中断。备份：$snapshot。旧版代码：$staging/previous。请按中文更新说明检查或回滚。" >&2' ERR
bash deploy/baota/install.sh "$WORD_HOST" "$owner"
bash deploy/baota/manage.sh migrate --check
systemctl is-active --quiet "$timer"
"$nginx" -t
"$nginx" -s reload
health=$(curl -fsS --max-time 10 "https://$WORD_HOST/healthz/")
test "$health" = ok
printf '%s\n' "$health"
