"""vault — маленький приватный файловый сервер с интерфейсом в стиле терминала.

Файлы лежат в папке VAULT_FILES_DIR (по умолчанию ./files) и раздаются только на чтение.
Вход по одному паролю. Настройки — в .env (создаётся командой `python3 vaultctl.py init`).
"""
import fnmatch
import hashlib
import hmac
import logging
import os
import stat
import threading
import time
import zipfile
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from flask import Flask, Response, jsonify, redirect, request, send_file, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix

from vaultctl import BASE_DIR, load_env_into_os, verify_password

load_env_into_os()


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


FILES_DIR = Path(os.environ.get("VAULT_FILES_DIR") or BASE_DIR / "files").resolve()
PASSWORD_HASH = os.environ.get("VAULT_PASSWORD_HASH", "").strip()
SECRET_KEY = os.environ.get("VAULT_SECRET_KEY", "").strip()
USER = os.environ.get("VAULT_USER", "guest")
HOST = os.environ.get("VAULT_HOSTNAME", "vault")
SESSION_HOURS = float(os.environ.get("VAULT_SESSION_HOURS", "12"))
SHOW_HIDDEN = env_bool("VAULT_SHOW_HIDDEN")
MAX_FAILS = int(os.environ.get("VAULT_MAX_FAILS", "5"))
LOCK_SECONDS = int(float(os.environ.get("VAULT_LOCK_MINUTES", "15")) * 60)

MAX_LIST = 5000            # максимум элементов в одной папке
MAX_WALK = 2000            # максимум результатов find/tree
CAT_MAX_BYTES = 512 * 1024 # cat показывает файлы до 512 КБ

if not PASSWORD_HASH or not SECRET_KEY:
    raise SystemExit("vault: не заданы VAULT_PASSWORD_HASH / VAULT_SECRET_KEY. Запустите: python3 vaultctl.py init")
if not FILES_DIR.is_dir():
    raise SystemExit(f"vault: папка с файлами не найдена: {FILES_DIR}")

# Отпечаток пароля кладётся в сессию: смена пароля автоматически разлогинивает всех.
PW_FINGERPRINT = hashlib.sha256(PASSWORD_HASH.encode()).hexdigest()[:16]

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(
    SECRET_KEY=SECRET_KEY,
    SESSION_COOKIE_NAME="vault_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=env_bool("VAULT_COOKIE_SECURE"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
    MAX_CONTENT_LENGTH=16 * 1024,
)
if env_bool("VAULT_TRUST_PROXY"):
    # Включать только если приложение стоит за reverse proxy (Caddy/nginx),
    # иначе клиент сможет подделать свой IP и обойти защиту от перебора.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

log = logging.getLogger("vault")
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s vault %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.path.startswith(("/api/", "/dl")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------ защита от перебора --

class LoginLimiter:
    """MAX_FAILS неудачных попыток с одного IP -> блокировка на LOCK_SECONDS."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = {}  # ip -> [неудачные попытки, время последней]

    def begin(self, ip: str) -> int:
        """Резервирует попытку. Возвращает 0 или сколько секунд ждать."""
        now = time.monotonic()
        with self._lock:
            if len(self._state) > 10000:
                self._state = {k: v for k, v in self._state.items() if now - v[1] < LOCK_SECONDS}
            count, last = self._state.get(ip, (0, now))
            if now - last >= LOCK_SECONDS:
                count = 0
            if count >= MAX_FAILS:
                return int(LOCK_SECONDS - (now - last)) + 1
            # Попытка засчитывается сразу — параллельные запросы не обойдут лимит.
            self._state[ip] = [count + 1, now]
            return 0

    def remaining(self, ip: str) -> int:
        with self._lock:
            return max(0, MAX_FAILS - self._state.get(ip, (0, 0))[0])

    def success(self, ip: str) -> None:
        with self._lock:
            self._state.pop(ip, None)


limiter = LoginLimiter()
hash_slots = threading.BoundedSemaphore(2)  # не больше двух scrypt одновременно


def authed() -> bool:
    return session.get("auth") is True and hmac.compare_digest(str(session.get("fp", "")), PW_FINGERPRINT)


def api_auth(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not authed():
            return jsonify(error="Permission denied: not logged in"), 401
        return view(*args, **kwargs)
    return wrapper


# ------------------------------------------------------------ файлы/пути --

class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


@app.errorhandler(NotFound)
def _not_found(_e):
    return jsonify(error="No such file or directory"), 404


@app.errorhandler(BadRequest)
def _bad_request(e):
    return jsonify(error=str(e)), 400


@app.errorhandler(PermissionError)
def _forbidden(_e):
    return jsonify(error="Permission denied"), 403


def is_hidden(name: str) -> bool:
    return name.startswith(".") and not SHOW_HIDDEN


def inside_root(real: Path) -> bool:
    return real == FILES_DIR or FILES_DIR in real.parents


def split_rel(rel: str) -> list:
    parts = [p for p in (rel or "").split("/") if p not in ("", ".")]
    for p in parts:
        if p == ".." or "\x00" in p or is_hidden(p):
            raise NotFound()
    return parts


def resolve(rel: str) -> Path:
    """Относительный путь из запроса -> реальный путь внутри FILES_DIR.
    Блокирует '..', скрытые файлы и симлинки, ведущие наружу."""
    parts = split_rel(rel)
    try:
        real = FILES_DIR.joinpath(*parts).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise NotFound()
    if not inside_root(real):
        raise NotFound()
    return real


def entry_info(name: str, st: os.stat_result) -> dict:
    is_dir = stat.S_ISDIR(st.st_mode)
    return {
        "name": name,
        "type": "dir" if is_dir else "file",
        "size": None if is_dir else st.st_size,
        "mtime": int(st.st_mtime),
        "mode": stat.filemode(st.st_mode),
    }


def scan_dir(directory: Path, limit: int = MAX_LIST):
    """Список (info, path, is_symlink) — папки первыми, потом файлы по имени."""
    items = []
    with os.scandir(directory) as it:
        for e in it:
            if is_hidden(e.name):
                continue
            try:
                link = e.is_symlink()
                if link and not inside_root(Path(e.path).resolve(strict=True)):
                    continue
                st = e.stat()
            except (OSError, RuntimeError):
                continue
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                continue
            items.append((entry_info(e.name, st), Path(e.path), link))
            if len(items) >= limit:
                break
    items.sort(key=lambda x: (x[0]["type"] != "dir", x[0]["name"].casefold()))
    return items


def walk(root: Path, max_depth: int, rel=(), depth=0):
    """Рекурсивный обход в порядке tree: (относительные части, info, path, depth)."""
    try:
        items = scan_dir(root)
    except OSError:
        if depth == 0:
            raise
        return  # нечитаемую вложенную папку просто пропускаем
    for info, path, link in items:
        parts = rel + (info["name"],)
        yield parts, info, path, depth
        if info["type"] == "dir" and not link and depth + 1 < max_depth:
            yield from walk(path, max_depth, parts, depth + 1)


def norm(rel: str) -> str:
    return "/".join(split_rel(rel))


def content_disposition(filename: str) -> str:
    fallback = filename.encode("ascii", "ignore").decode().replace('"', "").replace("\\", "") or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


# ------------------------------------------------------------------- API --

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html", max_age=0)


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.get("/api/me")
def me():
    data = {"authed": authed(), "user": USER, "host": HOST}
    if data["authed"]:
        files = dirs = total = 0
        for _parts, info, _path, _d in walk(FILES_DIR, 32):
            if info["type"] == "dir":
                dirs += 1
            else:
                files += 1
                total += info["size"]
            if files + dirs >= 50000:
                data["stats_truncated"] = True
                break
        data.update(files=files, dirs=dirs, total=total, session_hours=SESSION_HOURS)
    return jsonify(data)


@app.post("/api/login")
def login():
    ip = request.remote_addr or "unknown"
    wait = limiter.begin(ip)
    if wait:
        log.warning("login blocked (locked) ip=%s", ip)
        return jsonify(error="locked", retry_after=wait), 429
    payload = request.get_json(silent=True) or {}
    password = payload.get("password")
    if not isinstance(password, str) or len(password) > 1024:
        password = ""
    with hash_slots:
        ok = verify_password(password, PASSWORD_HASH)
    if not ok:
        log.warning("login failed ip=%s", ip)
        time.sleep(0.3)
        return jsonify(error="denied", attempts_left=limiter.remaining(ip)), 401
    limiter.success(ip)
    session.clear()
    session.permanent = True
    session.update(auth=True, fp=PW_FINGERPRINT, t=int(time.time()))
    log.info("login ok ip=%s", ip)
    return jsonify(ok=True, user=USER, host=HOST)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/ls")
@api_auth
def api_ls():
    rel = request.args.get("path", "")
    target = resolve(rel)
    if target.is_dir():
        return jsonify(kind="dir", path=norm(rel), entries=[i for i, _p, _l in scan_dir(target)])
    name = norm(rel).rsplit("/", 1)[-1]
    return jsonify(kind="file", path=norm(rel), entry=entry_info(name, target.stat()))


@app.get("/api/stat")
@api_auth
def api_stat():
    rel = request.args.get("path", "")
    target = resolve(rel)
    name = norm(rel).rsplit("/", 1)[-1] or HOST
    return jsonify(entry_info(name, target.stat()))


@app.get("/api/cat")
@api_auth
def api_cat():
    target = resolve(request.args.get("path", ""))
    if target.is_dir():
        raise BadRequest("Is a directory")
    size = target.stat().st_size
    if size > CAT_MAX_BYTES:
        raise BadRequest(f"file is too large to display ({size} bytes), use: get")
    data = target.read_bytes()
    if b"\x00" in data[:8192]:
        raise BadRequest("binary file, use: get")
    return jsonify(text=data.decode("utf-8", errors="replace"))


@app.get("/api/walk")
@api_auth
def api_walk():
    """find (q=шаблон имени) и tree (depth=глубина)."""
    root = resolve(request.args.get("path", ""))
    if not root.is_dir():
        raise BadRequest("Not a directory")
    pattern = request.args.get("q", "").strip().casefold()
    if pattern and not any(c in pattern for c in "*?["):
        pattern = f"*{pattern}*"
    try:
        depth = max(1, min(int(request.args.get("depth", "32")), 32))
    except ValueError:
        depth = 32
    results, truncated = [], False
    for parts, info, _path, d in walk(root, depth):
        if pattern and not fnmatch.fnmatchcase(info["name"].casefold(), pattern):
            continue
        if len(results) >= MAX_WALK:
            truncated = True
            break
        results.append({**info, "path": "/".join(parts), "depth": d})
    return jsonify(entries=results, truncated=truncated)


# ------------------------------------------------------------- скачивание --

@app.get("/dl/")
@app.get("/dl/<path:rel>")
def download(rel=""):
    if not authed():
        return redirect("/")
    target = resolve(rel)
    name = norm(rel).rsplit("/", 1)[-1] or HOST
    if target.is_dir():
        return zip_response(target, name)
    # conditional=True — поддержка Range: докачка и многопоточные загрузчики.
    return send_file(target, as_attachment=True, download_name=name, conditional=True, max_age=0)


class _ZipSink:
    """Файлоподобный буфер без seek: zipfile пишет в него, мы отдаём куски клиенту."""

    def __init__(self):
        self.buf = bytearray()
        self.pos = 0

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def take(self) -> bytes:
        data = bytes(self.buf)
        self.buf.clear()
        return data


def zip_response(root: Path, name: str) -> Response:
    """Папка отдаётся zip-архивом «на лету», без временных файлов и без сжатия
    (большинство больших файлов и так сжаты, а CPU у VPS не резиновый)."""
    items = list(walk(root, 64))
    log.info("zip download %s (%d entries)", name, len(items))

    def generate():
        sink = _ZipSink()
        with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for parts, info, path, _d in items:
                arcname = "/".join((name,) + parts)
                try:
                    zi = zipfile.ZipInfo.from_file(path, arcname, strict_timestamps=False)
                    if info["type"] == "dir":
                        zf.writestr(zi, b"")
                    else:
                        with open(path, "rb") as src, zf.open(zi, "w") as dst:
                            while chunk := src.read(1024 * 1024):
                                dst.write(chunk)
                                if len(sink.buf) >= 256 * 1024:
                                    yield sink.take()
                except OSError as e:
                    log.warning("zip: skip %s: %s", arcname, e)
                if sink.buf:
                    yield sink.take()
        yield sink.take()

    resp = Response(generate(), mimetype="application/zip", direct_passthrough=True)
    resp.headers["Content-Disposition"] = content_disposition(f"{name}.zip")
    return resp


if __name__ == "__main__":
    # Локальный запуск для проверки. На сервере используйте gunicorn (см. README).
    app.run(host=os.environ.get("VAULT_BIND", "127.0.0.1"), port=int(os.environ.get("VAULT_PORT", "8000")))
