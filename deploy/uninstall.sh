#!/usr/bin/env bash
# Полный откат МЬЮЗАП APP. Другие сервисы не трогает, данные сохраняются в копии.
set -u
systemctl disable --now museup 2>/dev/null
rm -f /etc/systemd/system/museup.service
systemctl daemon-reload
[ -d /opt/museup_app ] && mv /opt/museup_app "/opt/museup_app-backup-$(date +%Y%m%d-%H%M)"
echo "МЬЮЗАП APP удалён, данные в /opt/museup_app-backup-*"
