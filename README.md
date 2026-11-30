# МЬЮЗАП APP

Telegram mini-app: доступ по Telegram ID, треки, релизы на лейбл, фото с вечеров.
Анимации обложки и эдиты — следующий этап (перенос движка из LUDUS EDITS).

- `index.html`, `config.js` — фронт (GitHub Pages). Демо без сервера: `?dev=1`, закрытый вход: `?dev=1&locked=1`.
- `server/` — Starlette + SQLite + бот.
- `deploy/` — установка и откат.
- `tests/api_test.py` — проверка API: `python3 tests/api_test.py`.

## Установка

    git clone https://github.com/raimtriger/museup-app /opt/museup_app && bash /opt/museup_app/deploy/install.sh

Сервис слушает только `127.0.0.1:8450`. Чтобы приложение заработало, нужен домен с HTTPS на этот порт,
потом его адрес вписывается в `config.js` и в `PUBLIC_URL` в `.env`.
В настройках nginx для домена: `client_max_body_size 25m;`.

## Обновление

    cd /opt/museup_app && git pull origin main && venv/bin/pip install -q -r server/requirements.txt && systemctl restart museup

## Откат обновления

    cd /opt/museup_app && git reset --hard HEAD@{1} && systemctl restart museup

## Удаление

    bash /opt/museup_app/deploy/uninstall.sh
