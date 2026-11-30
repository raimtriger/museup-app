"""Настройки, база, проверка подписи Telegram и отправка сообщений ботом."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl

log = logging.getLogger("museup")

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("MUSEUP_DATA", ROOT / "data"))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")      # внешний адрес API (для ссылок на скачивание)
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x}
CORS_ORIGINS = [o.strip().rstrip("/") for o in
                os.environ.get("CORS_ORIGINS", "https://raimtriger.github.io").split(",") if o.strip()]
# только локальные тесты: вход без Telegram. С настоящим токеном не включается никогда
DEV = os.environ.get("MUSEUP_DEV") == "1" and not BOT_TOKEN

for d in ("tracks", "covers", "photos", "uploads", "tmp"):
    (DATA / d).mkdir(parents=True, exist_ok=True)

_db = sqlite3.connect(DATA / "museup.db", check_same_thread=False)
_db.row_factory = sqlite3.Row
_lock = threading.Lock()
with _lock:
    _db.executescript("""
    CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, name TEXT, username TEXT,
        access TEXT NOT NULL DEFAULT 'none', created REAL);
    CREATE TABLE IF NOT EXISTS tracks(id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, path TEXT,
        ext TEXT, duration REAL, created REAL);
    CREATE TABLE IF NOT EXISTS releases(id TEXT PRIMARY KEY, user_id INTEGER, track_id TEXT, title TEXT,
        artist TEXT, authors TEXT, date TEXT, explicit INTEGER, rights_at REAL, cover TEXT,
        status TEXT, comment TEXT, created REAL, updated REAL);
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, date TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS photos(id TEXT PRIMARY KEY, event_id TEXT, created REAL);
    """)
    _db.commit()


def q(sql: str, args=(), one: bool = False):
    with _lock:
        cur = _db.execute(sql, args)
        rows = cur.fetchall()
        _db.commit()
    return (rows[0] if rows else None) if one else rows


# ---------- Telegram ----------
def verify_init_data(init_data: str, token: str, max_age: int = 86400) -> dict | None:
    """Официальная проверка подписи Telegram WebApp initData."""
    if not token or not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got = pairs.pop("hash", "")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs.get("user", ""))
        return user if isinstance(user.get("id"), int) else None
    except Exception:
        return None


def upsert_user(tg: dict) -> sqlite3.Row:
    name = " ".join(x for x in (tg.get("first_name"), tg.get("last_name")) if x)
    uname = tg.get("username") or ""
    q("INSERT OR IGNORE INTO users(tg_id,name,username,created) VALUES(?,?,?,?)",
      (tg["id"], name or uname or "Артист", uname, time.time()))
    if uname:
        q("UPDATE users SET username=? WHERE tg_id=?", (uname, tg["id"]))
    return q("SELECT * FROM users WHERE tg_id=?", (tg["id"],), one=True)


def is_owner(tg_id: int) -> bool:
    return tg_id in OWNER_IDS


def access_of(u) -> str:
    return "active" if is_owner(u["tg_id"]) else u["access"]


def grant(tg_id: int, name: str = ""):
    q("INSERT OR IGNORE INTO users(tg_id,name,username,created) VALUES(?,?,'',?)",
      (tg_id, name or f"ID {tg_id}", time.time()))
    q("UPDATE users SET access='active' WHERE tg_id=?", (tg_id,))
    if name:
        q("UPDATE users SET name=? WHERE tg_id=?", (name, tg_id))
    send(tg_id, "Доступ в МЬЮЗАП открыт.", button=True)


def tg_call(method: str, timeout: int = 20, **params):
    if not BOT_TOKEN:
        return None
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                                     data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:   # в тексте ошибки не должно быть адреса с токеном
        log.warning("telegram %s: %s", method, type(e).__name__)
        return None


def _send_now(chat_id: int, text: str, markup: dict | None):
    extra = {"reply_markup": markup} if markup else {}
    tg_call("sendMessage", chat_id=chat_id, text=text, **extra)


def send(chat_id: int, text: str, button: bool = False, markup: dict | None = None):
    """Не блокирует запрос: отправка идёт в отдельном потоке."""
    if button and WEBAPP_URL:
        markup = {"inline_keyboard": [[{"text": "Открыть МЬЮЗАП", "web_app": {"url": WEBAPP_URL}}]]}
    if BOT_TOKEN:
        threading.Thread(target=_send_now, args=(chat_id, text, markup), daemon=True).start()


def notify_owners(text: str, markup: dict | None = None):
    for oid in OWNER_IDS:
        send(oid, text, markup=markup)


def handle_update(upd: dict):
    msg = upd.get("message") or {}
    if (msg.get("text") or "").startswith("/start") and msg.get("from"):
        u = upsert_user(msg["from"])
        text = "МЬЮЗАП: твоя студия и релизы." if access_of(u) == "active" else \
            f"МЬЮЗАП. Вход для своих. Твой Telegram ID: {u['tg_id']}. Открой приложение и запроси доступ."
        send(u["tg_id"], text, button=True)
    cb = upd.get("callback_query")
    if cb:
        data = cb.get("data") or ""
        ok = is_owner(cb["from"]["id"]) and data.startswith("grant:") and data[6:].isdigit()
        if ok:
            grant(int(data[6:]))
        tg_call("answerCallbackQuery", callback_query_id=cb["id"], text="Доступ выдан" if ok else "Нет прав")


def poll_forever():
    if WEBAPP_URL:
        tg_call("setChatMenuButton", menu_button={"type": "web_app", "text": "МЬЮЗАП",
                                                  "web_app": {"url": WEBAPP_URL}})
    offset = 0
    while True:
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?offset={offset}&timeout=50"
            with urllib.request.urlopen(url, timeout=60) as resp:
                r = json.load(resp)
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception:
                    log.exception("update failed")
        except Exception as e:
            log.warning("poll: %s", type(e).__name__)
            time.sleep(5)
