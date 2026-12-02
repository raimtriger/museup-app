#!/usr/bin/env bash
# Установка МЬЮЗАП APP. Слушает только 127.0.0.1:8450.
# nginx, VPN, фаервол и другие сервисы не трогает.
#   git clone https://github.com/raimtriger/museup-app /opt/museup_app && bash /opt/museup_app/deploy/install.sh
set -euo pipefail
APP=/opt/museup_app
PORT=8450

[ -f "$APP/server/main.py" ] || { echo "Нет $APP — сначала git clone"; exit 1; }
if ss -ltn | grep -q ":$PORT " && ! systemctl is-active --quiet museup; then echo "Порт $PORT занят — стоп"; exit 1; fi
command -v ffprobe >/dev/null || { echo "Нет ffmpeg: apt-get install -y ffmpeg"; exit 1; }
python3 -c 'import ensurepip' 2>/dev/null || { echo "Нет venv: apt-get install -y python3-venv"; exit 1; }

if [ ! -f "$APP/.env" ]; then
  read -rsp "Токен нового бота (не отображается): " TOKEN; echo
  read -rp  "Твой Telegram ID: " OWNER
  [[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "Это не похоже на токен"; exit 1; }
  [[ "$OWNER" =~ ^[0-9]+$ ]] || { echo "ID — только цифры"; exit 1; }
  (umask 077; cat > "$APP/.env" <<ENV
BOT_TOKEN=$TOKEN
OWNER_IDS=$OWNER
WEBAPP_URL=https://raimtriger.github.io/museup-app/
CORS_ORIGINS=https://raimtriger.github.io
PUBLIC_URL=https://app.museupshow.ru
ENV
)
fi

id museup >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin museup
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q -r "$APP/server/requirements.txt"
mkdir -p "$APP/data"
chown -R museup:museup "$APP/data"
cp "$APP/deploy/museup.service" /etc/systemd/system/museup.service
systemctl daemon-reload
systemctl enable museup >/dev/null 2>&1
systemctl restart museup
sleep 4
if curl -fs "http://127.0.0.1:$PORT/api/health" | grep -q true; then echo "== ГОТОВО (локально). Дальше: домен и HTTPS."
else echo "== Сервис не отвечает:"; journalctl -u museup -n 30 --no-pager; exit 1; fi
