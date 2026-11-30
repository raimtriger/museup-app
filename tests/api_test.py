"""Сквозная проверка API на временной базе: подпись Telegram, доступы, треки, релизы, фото."""
import hashlib, hmac, io, json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request, uuid, wave, zipfile
from pathlib import Path
from urllib.parse import urlencode
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
TOKEN, OWNER, USER, PORT = "1:test", 111111, 222222, 8497
BASE = f"http://127.0.0.1:{PORT}/"
tmp = tempfile.mkdtemp()
env = {**os.environ, "BOT_TOKEN": TOKEN, "OWNER_IDS": str(OWNER), "MUSEUP_DATA": tmp, "MUSEUP_DEV": "1",
       "https_proxy": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}   # в Telegram тест не ходит
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.main:app", "--port", str(PORT)], cwd=ROOT, env=env,
                       stdout=subprocess.DEVNULL, stderr=open(f"{tmp}/log", "w"))

def init(uid, token=TOKEN, age=0):
    p = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": uid, "first_name": f"U{uid}"})}
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    p["hash"] = hmac.new(key, "\n".join(f"{k}={v}" for k, v in sorted(p.items())).encode(), hashlib.sha256).hexdigest()
    return {"X-Init-Data": urlencode(p)}

def call(path, who=None, method=None, data=None, js=None, headers=None):
    h = dict(headers or (init(who) if who else {}))
    if js is not None:
        data, h["Content-Type"] = json.dumps(js).encode(), "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as r:
            raw = r.read(); return r.status, json.loads(raw) if "json" in r.headers.get("content-type", "") else raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()

def multipart(fields, files):
    b = uuid.uuid4().hex; out = io.BytesIO()
    for k, v in fields.items():
        out.write(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, v in files.items():
        out.write(f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{k}.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode() + v + b"\r\n")
    out.write(f"--{b}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={b}"

def post_form(path, who, fields, files):
    body, ct = multipart(fields, files)
    return call(path, data=body, headers={**init(who), "Content-Type": ct})

def jpg(size):
    b = io.BytesIO(); Image.new("RGB", (size, size), (200, 20, 20)).save(b, "JPEG"); return b.getvalue()

n = 0
def check(name, cond, extra=""):
    global n; n += 1
    if not cond: raise AssertionError(f"{name} {extra}")
    print("ok", name)

try:
    for _ in range(50):
        try: call("api/health"); break
        except OSError: time.sleep(0.2)
    check("без подписи 401", call("api/me")[0] == 401)
    check("чужой токен 401", call("api/me", headers=init(USER, "2:bad"))[0] == 401)
    check("старая подпись 401", call("api/me", headers=init(USER, age=90000))[0] == 401)
    check("dev-вход закрыт при токене", call("api/me", headers={"X-Dev-User": str(OWNER)})[0] == 401)
    check("новый без доступа", call("api/me", USER)[1]["access"] == "none")
    check("закрыто до доступа", call("api/tracks", USER)[0] == 403 and call("api/events", USER)[0] == 403)
    check("админка чужому закрыта", call("api/admin/users", USER)[0] == 403)
    check("заявка", call("api/access/request", USER, method="POST")[1]["access"] == "pending")
    check("выдача по ID", call("api/admin/users", OWNER, js={"tg_id": str(USER), "name": "Артист"})[0] == 200)
    check("доступ открыт", call("api/me", USER)[1]["access"] == "active")

    w = io.BytesIO()
    with wave.open(w, "wb") as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(8000); f.writeframes(b"\0\0" * 8000 * 70)
    audio, uid = w.getvalue(), uuid.uuid4().hex[:24]
    half = len(audio) // 2
    check("кусок 1", call(f"api/uploads/{uid}?offset=0", USER, data=audio[:half])[1]["size"] == half)
    check("повтор куска не дублируется", call(f"api/uploads/{uid}?offset=0", USER, data=audio[:half])[1]["size"] == half)
    check("кусок 2", call(f"api/uploads/{uid}?offset={half}", USER, data=audio[half:])[1]["size"] == len(audio))
    st, track = call("api/tracks", USER, js={"upload_id": uid, "title": "Песня"})
    check("трек создан", st == 200 and track["ext"] == "wav" and round(track["duration"]) == 70, track)
    bad = uuid.uuid4().hex[:24]; call(f"api/uploads/{bad}?offset=0", USER, data=b"not audio" * 100)
    check("не аудио отклонено", call("api/tracks", USER, js={"upload_id": bad})[0] == 400)

    fields = {"track_id": track["id"], "title": "Песня", "artist": "Артист", "authors": "Имя Фамилия",
              "date": "2099-01-01", "rights": "1"}
    check("маленькая обложка отклонена", post_form("api/releases", USER, fields, {"cover": jpg(1000)})[0] == 400)
    check("без прав отклонено", post_form("api/releases", USER, {**fields, "rights": ""}, {"cover": jpg(3000)})[0] == 400)
    st, rel = post_form("api/releases", USER, fields, {"cover": jpg(3000)})
    check("релиз отправлен", st == 200 and rel["status"] == "review", rel)
    check("дубль отклонён", post_form("api/releases", USER, fields, {"cover": jpg(3000)})[0] == 409)
    check("трек в релизе не удалить", call(f"api/tracks/{track['id']}", USER, method="DELETE")[0] == 409)
    rid = rel["id"]
    check("артист статус не меняет", call(f"api/admin/releases/{rid}/status", USER, js={"status": "approved"})[0] == 403)
    check("возврат без причины нельзя", call(f"api/admin/releases/{rid}/status", OWNER, js={"status": "returned"})[0] == 400)
    call(f"api/admin/releases/{rid}/status", OWNER, js={"status": "returned", "comment": "обложка"})
    check("исправление", post_form("api/releases", USER, fields, {"cover": jpg(3000)})[1]["status"] == "review")
    check("пакет только создателю", call(f"api/admin/releases/{rid}/package", USER)[0] == 403)
    path = call(f"api/admin/releases/{rid}/package", OWNER)[1]["path"]
    st, raw = call(path)
    z = zipfile.ZipFile(io.BytesIO(raw))
    check("zip с WAV, обложкой и данными", st == 200 and sorted(z.namelist()) == ["cover.jpg", "metadata.json", "track.wav"])
    check("подделка ссылки 403", call(path[:-1] + ("0" if path[-1] != "0" else "1"))[0] == 403)

    check("вечер создаёт только создатель", call("api/events", USER, js={"date": "2026-11-14"})[0] == 403)
    ev = call("api/events", OWNER, js={"date": "2026-11-14"})[1][0]
    st, ph = post_form(f"api/events/{ev['id']}/photos", OWNER, {}, {"photo": jpg(1500)})
    check("фото добавлено", st == 200, ph)
    st, raw = call(f"api/photos/{ph['id']}", USER)
    check("превью 720", st == 200 and Image.open(io.BytesIO(raw)).width == 720)
    check("фото без доступа закрыто", call(f"api/photos/{ph['id']}", 333333)[0] == 403)
    check("артист не удаляет фото", call(f"api/photos/{ph['id']}", USER, method="DELETE")[0] == 403)
    call(f"api/admin/users/{USER}", OWNER, method="DELETE")
    check("доступ забран", call("api/tracks", USER)[0] == 403)
    print(f"Все {n} проверок прошли")
except Exception:
    print(open(f"{tmp}/log").read()[-3000:]); raise
finally:
    srv.terminate()
