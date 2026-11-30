"""МЬЮЗАП APP — API мини-аппки: доступы, треки, релизы, фото. Тяжёлых процессов здесь нет.

Запуск: uvicorn server.main:app --host 127.0.0.1 --port 8450
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import logging
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from PIL import Image, ImageOps
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from . import core
from .core import DATA, q

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

MAX_AUDIO = 160 * 1024 * 1024      # 8 минут WAV 24 бит
MAX_CHUNK = 2 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024
MAX_TRACKS = 5                     # на человека, кроме создателя: диск небольшой
MIN_FREE = 2 * 1024 ** 3           # столько места на диске не трогаем
STATUSES = ("review", "returned", "approved", "distributor", "published")
STATUS_TEXT = {"returned": "вернули на правку", "approved": "одобрен лейблом",
               "distributor": "отправлен дистрибьютору", "published": "вышел на площадках", "review": "на проверке"}
Image.MAX_IMAGE_PIXELS = 50_000_000


def fail(code: int, msg: str):
    raise HTTPException(code, msg)


# ---------- кто пришёл ----------
def who(request: Request):
    dev = request.headers.get("x-dev-user", "")
    if core.DEV and dev.isdigit():
        return core.upsert_user({"id": int(dev), "first_name": "Dev"})
    tg = core.verify_init_data(request.headers.get("x-init-data", ""), core.BOT_TOKEN)
    if not tg:
        fail(401, "Открой приложение из Telegram")
    return core.upsert_user(tg)


def member(request: Request):
    u = who(request)
    if core.access_of(u) != "active":
        fail(403, "Нет доступа")
    return u


def owner(request: Request):
    u = who(request)
    if not core.is_owner(u["tg_id"]):
        fail(403, "Только для создателя")
    return u


async def body_json(request: Request) -> dict:
    try:
        data = await request.json()
        assert isinstance(data, dict)
        return data
    except Exception:
        fail(400, "Неверный запрос")


def clean(v, limit: int = 120) -> str:
    return re.sub(r"[\x00-\x1f]", " ", str(v or "")).strip()[:limit]


def check_disk():
    if shutil.disk_usage(DATA).free < MIN_FREE:
        fail(507, "На сервере мало места. Напиши команде МЬЮЗАП")


# ---------- доступ ----------
async def health(request):
    return JSONResponse({"ok": True})


async def me(request):
    u = who(request)
    return JSONResponse({"id": u["tg_id"], "name": u["name"], "access": core.access_of(u),
                         "owner": core.is_owner(u["tg_id"])})


async def access_request(request):
    u = who(request)
    if u["access"] == "none" and not core.is_owner(u["tg_id"]):
        q("UPDATE users SET access='pending' WHERE tg_id=?", (u["tg_id"],))
        tag = f" @{u['username']}" if u["username"] else ""
        core.notify_owners(f"Заявка в МЬЮЗАП: {u['name']}{tag}, ID {u['tg_id']}",
                           {"inline_keyboard": [[{"text": "Впустить", "callback_data": f"grant:{u['tg_id']}"}]]})
    u = q("SELECT * FROM users WHERE tg_id=?", (u["tg_id"],), one=True)
    return JSONResponse({"access": core.access_of(u)})


async def admin_users(request):
    owner(request)
    if request.method == "POST":
        b = await body_json(request)
        tid = str(b.get("tg_id", "")).strip()
        if not re.fullmatch(r"[1-9]\d{4,14}", tid):
            fail(400, "Telegram ID — это число")
        core.grant(int(tid), clean(b.get("name"), 80))
    rows = q("SELECT tg_id,name,username,access FROM users WHERE access!='none' ORDER BY access='pending' DESC, created DESC")
    return JSONResponse([dict(r) for r in rows])


async def admin_user_delete(request):
    owner(request)
    q("UPDATE users SET access='none' WHERE tg_id=?", (request.path_params["tid"],))
    return JSONResponse({"ok": True})


# ---------- треки ----------
def part_path(u, uid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16,32}", uid):
        fail(400, "bad upload id")
    return DATA / "uploads" / f"{u['tg_id']}_{uid}.part"


async def upload(request):
    """Загрузка кусками: после обрыва клиент спрашивает размер и дописывает с того же места."""
    u = member(request)
    part = part_path(u, request.path_params["uid"])
    size = part.stat().st_size if part.exists() else 0
    if request.method == "GET":
        return JSONResponse({"size": size})
    check_disk()
    for old in (DATA / "uploads").glob("*.part"):     # брошенные загрузки старше суток
        if old != part and time.time() - old.stat().st_mtime > 86400:
            old.unlink(missing_ok=True)
    if len(list((DATA / "uploads").glob(f"{u['tg_id']}_*.part"))) >= 3 and not part.exists():
        fail(429, "Слишком много незаконченных загрузок")
    chunk = bytearray()
    async for piece in request.stream():
        chunk += piece
        if len(chunk) > MAX_CHUNK:
            fail(413, "Слишком большой кусок")
    size = part.stat().st_size if part.exists() else 0   # перечитываем: пока шло тело, мог прийти повтор
    if request.query_params.get("offset") != str(size):
        return JSONResponse({"size": size})
    if size + len(chunk) > MAX_AUDIO:
        part.unlink(missing_ok=True)
        fail(413, "Файл больше 160 МБ")
    with open(part, "ab") as f:
        f.write(chunk)
    return JSONResponse({"size": size + len(chunk)})


def probe(path: Path) -> tuple[str, float]:
    """Формат и длительность; всё, что не WAV и не MP3, отклоняем."""
    r = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
                        "format=format_name,duration", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=30)
    try:
        f = json.loads(r.stdout)["format"]
        ext = {"wav": "wav", "mp3": "mp3"}[f["format_name"]]
        return ext, float(f["duration"])
    except Exception:
        return "", 0.0


def track_json(t) -> dict:
    return {"id": t["id"], "title": t["title"], "ext": t["ext"], "duration": t["duration"]}


async def tracks(request):
    u = member(request)
    if request.method == "POST":
        b = await body_json(request)
        part = part_path(u, str(b.get("upload_id", "")))
        if not part.exists():
            fail(400, "Файл не загружен")
        n = q("SELECT COUNT(*) c FROM tracks WHERE user_id=?", (u["tg_id"],), one=True)["c"]
        if n >= MAX_TRACKS and not core.is_owner(u["tg_id"]):
            fail(409, f"Можно хранить до {MAX_TRACKS} треков. Удали лишний")
        ext, dur = await run_in_threadpool(probe, part)
        if not ext or not 5 <= dur <= 8 * 60:
            part.unlink(missing_ok=True)
            fail(400, "Нужен WAV или MP3 длиной до 8 минут")
        tid = uuid.uuid4().hex[:12]
        dst = DATA / "tracks" / f"{tid}.{ext}"
        part.replace(dst)
        q("INSERT INTO tracks VALUES(?,?,?,?,?,?,?)",
          (tid, u["tg_id"], clean(b.get("title")) or "Без названия", str(dst), ext, dur, time.time()))
        return JSONResponse(track_json(q("SELECT * FROM tracks WHERE id=?", (tid,), one=True)))
    rows = q("SELECT * FROM tracks WHERE user_id=? ORDER BY created DESC", (u["tg_id"],))
    return JSONResponse([track_json(r) for r in rows])


async def track_delete(request):
    u = member(request)
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (request.path_params["tid"], u["tg_id"]), one=True)
    if not t:
        fail(404, "Трек не найден")
    if q("SELECT 1 FROM releases WHERE track_id=?", (t["id"],), one=True):
        fail(409, "Трек уже в релизе, удалить нельзя")
    Path(t["path"]).unlink(missing_ok=True)
    q("DELETE FROM tracks WHERE id=?", (t["id"],))
    return JSONResponse({"ok": True})


# ---------- релизы ----------
def save_cover(src, dst: Path):
    try:
        with Image.open(src) as im:
            if im.format not in ("JPEG", "PNG") or im.width != im.height or im.width < 3000:
                raise ValueError
            if im.width > 6000:
                raise ValueError
            im.convert("RGB").save(dst, "JPEG", quality=95)
    except Exception:
        dst.unlink(missing_ok=True)
        fail(400, "Обложка: квадрат JPG или PNG от 3000 до 6000 px")


def release_json(r) -> dict:
    return {k: r[k] for k in ("id", "title", "artist", "authors", "date", "explicit", "status", "comment")}


async def releases(request):
    u = member(request)
    if request.method == "GET":
        rows = q("SELECT * FROM releases WHERE user_id=? ORDER BY created DESC", (u["tg_id"],))
        return JSONResponse([release_json(r) for r in rows])
    check_disk()
    if int(request.headers.get("content-length") or 0) > MAX_IMAGE:
        fail(413, "Обложка больше 20 МБ")
    async with request.form(max_files=1, max_fields=12) as form:
        t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (str(form.get("track_id")), u["tg_id"]), one=True)
        if not t:
            fail(400, "Выбери трек")
        if t["ext"] != "wav":
            fail(400, "Для релиза нужен WAV")
        old = q("SELECT * FROM releases WHERE track_id=?", (t["id"],), one=True)
        if old and old["status"] != "returned":
            fail(409, "Этот трек уже отправлен")
        title, artist, authors = (clean(form.get(k), 200) for k in ("title", "artist", "authors"))
        if not (title and artist and authors):
            fail(400, "Заполни название, исполнителя и авторов")
        try:
            date = datetime.date.fromisoformat(str(form.get("date")))
        except ValueError:
            fail(400, "Укажи дату выхода")
        if date <= datetime.date.today():
            fail(400, "Дата выхода должна быть в будущем")
        if form.get("rights") != "1":
            fail(400, "Нужно подтвердить права")
        cover = form.get("cover")
        if not hasattr(cover, "file"):
            fail(400, "Добавь обложку")
        rid = old["id"] if old else uuid.uuid4().hex[:12]
        dst = DATA / "covers" / f"{rid}.jpg"
        await run_in_threadpool(save_cover, cover.file, dst)
        now = time.time()
        q("INSERT OR REPLACE INTO releases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (rid, u["tg_id"], t["id"], title, artist, authors, date.isoformat(),
           int(form.get("explicit") == "1"), now, str(dst), "review", "", old["created"] if old else now, now))
    core.notify_owners(f"Новый релиз на проверку: {artist} — {title}")
    return JSONResponse(release_json(q("SELECT * FROM releases WHERE id=?", (rid,), one=True)))


async def admin_releases(request):
    owner(request)
    rows = q("SELECT * FROM releases ORDER BY status='review' DESC, updated DESC")
    return JSONResponse([release_json(r) for r in rows])


async def admin_release_status(request):
    owner(request)
    b = await body_json(request)
    r = q("SELECT * FROM releases WHERE id=?", (request.path_params["rid"],), one=True)
    if not r:
        fail(404, "Релиз не найден")
    status, comment = b.get("status"), clean(b.get("comment"), 500)
    if status not in STATUSES:
        fail(400, "Неизвестный статус")
    if status == "returned" and not comment:
        fail(400, "Напиши, что поправить")
    q("UPDATE releases SET status=?, comment=?, updated=? WHERE id=?", (status, comment, time.time(), r["id"]))
    core.send(r["user_id"], f"Релиз «{r['title']}»: {STATUS_TEXT[status]}." + (f"\n{comment}" if comment else ""),
              button=True)
    return JSONResponse({"ok": True})


# ---------- пакет для дистрибьютора: временная подписанная ссылка ----------
def sign(rid: str, exp: int) -> str:
    key = hashlib.sha256(("dl:" + (core.BOT_TOKEN or "dev")).encode()).digest()
    return hmac.new(key, f"{rid}:{exp}".encode(), hashlib.sha256).hexdigest()


async def package_link(request):
    owner(request)
    rid = request.path_params["rid"]
    if not q("SELECT 1 FROM releases WHERE id=?", (rid,), one=True):
        fail(404, "Релиз не найден")
    exp = int(time.time()) + 900
    return JSONResponse({"path": f"dl/{rid}.zip?exp={exp}&sig={sign(rid, exp)}", "base": core.PUBLIC_URL})


def build_zip(r, t, dst: Path):
    meta = {**release_json(r), "label": "МЬЮЗАП", "artist_tg_id": r["user_id"],
            "rights_accepted_at": datetime.datetime.fromtimestamp(r["rights_at"]).isoformat(timespec="seconds"),
            "duration_sec": round(t["duration"])}
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_STORED) as z:      # без сжатия: не грузим процессор
        z.write(t["path"], "track.wav")
        z.write(r["cover"], "cover.jpg")
        z.writestr("metadata.json", json.dumps(meta, ensure_ascii=False, indent=2))


async def package(request):
    rid = request.path_params["rid"]
    exp = request.query_params.get("exp", "")
    sig = request.query_params.get("sig", "")
    if not (exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig.encode(), sign(rid, int(exp)).encode())):
        fail(403, "Ссылка устарела")
    r = q("SELECT * FROM releases WHERE id=?", (rid,), one=True)
    t = r and q("SELECT * FROM tracks WHERE id=?", (r["track_id"],), one=True)
    if not t:
        fail(404, "Релиз не найден")
    check_disk()
    dst = DATA / "tmp" / f"{rid}-{uuid.uuid4().hex[:6]}.zip"
    await run_in_threadpool(build_zip, r, t, dst)
    return FileResponse(dst, filename=f"museup-{rid}.zip", media_type="application/zip",
                        background=BackgroundTask(dst.unlink, missing_ok=True))


# ---------- фото с вечеров ----------
async def events(request):
    if request.method == "POST":
        owner(request)
        b = await body_json(request)
        try:
            date = datetime.date.fromisoformat(str(b.get("date"))).isoformat()
        except ValueError:
            fail(400, "Укажи дату")
        ev = q("SELECT * FROM events WHERE date=?", (date,), one=True)
        if not ev:
            q("INSERT INTO events VALUES(?,?,?)", (uuid.uuid4().hex[:12], date, time.time()))
    else:
        member(request)
    out = []
    for e in q("SELECT * FROM events ORDER BY date DESC"):
        ph = q("SELECT id FROM photos WHERE event_id=? ORDER BY created", (e["id"],))
        out.append({"id": e["id"], "date": e["date"], "photos": [p["id"] for p in ph]})
    return JSONResponse(out)


_img_lock = threading.Lock()   # по одной картинке: 1 vCPU


def save_photo(src, pid: str):
    try:
        with _img_lock, Image.open(src) as im:
            if im.format not in ("JPEG", "PNG", "WEBP"):
                raise ValueError
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((2048, 2048))
            im.save(DATA / "photos" / f"{pid}.jpg", "JPEG", quality=85)
            im.thumbnail((720, 720))
            im.save(DATA / "photos" / f"{pid}_s.jpg", "JPEG", quality=75)
    except Exception:
        fail(400, "Нужна картинка JPG, PNG или WEBP")


async def photo_add(request):
    owner(request)
    check_disk()
    eid = request.path_params["eid"]
    if not q("SELECT 1 FROM events WHERE id=?", (eid,), one=True):
        fail(404, "Вечер не найден")
    if int(request.headers.get("content-length") or 0) > MAX_IMAGE:
        fail(413, "Фото больше 20 МБ")
    async with request.form(max_files=1, max_fields=2) as form:
        f = form.get("photo")
        if not hasattr(f, "file"):
            fail(400, "Нет файла")
        pid = uuid.uuid4().hex[:16]
        await run_in_threadpool(save_photo, f.file, pid)
    q("INSERT INTO photos VALUES(?,?,?)", (pid, eid, time.time()))
    return JSONResponse({"id": pid})


async def photo(request):
    pid = request.path_params["pid"]
    if request.method == "DELETE":
        owner(request)
    else:
        member(request)
    if not q("SELECT 1 FROM photos WHERE id=?", (pid,), one=True):
        fail(404, "Фото не найдено")
    if request.method == "DELETE":
        for suffix in ("", "_s"):
            (DATA / "photos" / f"{pid}{suffix}.jpg").unlink(missing_ok=True)
        q("DELETE FROM photos WHERE id=?", (pid,))
        return JSONResponse({"ok": True})
    suffix = "" if request.query_params.get("full") else "_s"
    return FileResponse(DATA / "photos" / f"{pid}{suffix}.jpg", headers={"Cache-Control": "private, max-age=604800"})


async def on_error(request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@asynccontextmanager
async def lifespan(app):
    if core.BOT_TOKEN:
        threading.Thread(target=core.poll_forever, daemon=True, name="tg-poll").start()
    if not core.OWNER_IDS:
        core.log.warning("OWNER_IDS пуст: в админку никто не попадёт")
    yield


app = Starlette(
    lifespan=lifespan,
    exception_handlers={HTTPException: on_error},
    middleware=[Middleware(CORSMiddleware, allow_origins=core.CORS_ORIGINS, max_age=86400,
                           allow_methods=["GET", "POST", "DELETE"], allow_headers=["*"])],
    routes=[
        Route("/api/health", health),
        Route("/api/me", me),
        Route("/api/access/request", access_request, methods=["POST"]),
        Route("/api/admin/users", admin_users, methods=["GET", "POST"]),
        Route("/api/admin/users/{tid:int}", admin_user_delete, methods=["DELETE"]),
        Route("/api/uploads/{uid}", upload, methods=["GET", "POST"]),
        Route("/api/tracks", tracks, methods=["GET", "POST"]),
        Route("/api/tracks/{tid}", track_delete, methods=["DELETE"]),
        Route("/api/releases", releases, methods=["GET", "POST"]),
        Route("/api/admin/releases", admin_releases),
        Route("/api/admin/releases/{rid}/status", admin_release_status, methods=["POST"]),
        Route("/api/admin/releases/{rid}/package", package_link),
        Route("/dl/{rid}.zip", package),
        Route("/api/events", events, methods=["GET", "POST"]),
        Route("/api/events/{eid}/photos", photo_add, methods=["POST"]),
        Route("/api/photos/{pid}", photo, methods=["GET", "DELETE"]),
    ],
)
