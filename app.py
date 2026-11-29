"""vault — приватное файлохранилище с интерфейсом в стиле терминала Linux.

Файлы лежат в VAULT_FILES_DIR (по умолчанию ./files), пользователи — в SQLite (./data/vault.db).
Права пользователей: r — скачивание, w — загрузка и создание папок, d — удаление и
переименование, a — администратор. Пользователя можно ограничить своей папкой (home).
"""
import errno
import fnmatch
import html
import logging
import mimetypes
import os
import re
import secrets
import shutil
import stat
import threading
import time
import zipfile
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlparse

from flask import Flask, Response, g, jsonify, redirect, request, send_file, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix

import vaultctl as core

core.load_env_into_os()
os.umask(0o022)  # загруженные файлы: 644, папки: 755


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


FILES_DIR = core.files_dir().resolve()
DATA_DIR = core.data_dir().resolve()
DB_PATH = DATA_DIR / "vault.db"
SECRET_KEY = os.environ.get("VAULT_SECRET_KEY", "").strip()
HOST = os.environ.get("VAULT_HOSTNAME", "vault")
SESSION_HOURS = env_num("VAULT_SESSION_HOURS", 12)
SHOW_HIDDEN = env_bool("VAULT_SHOW_HIDDEN")
MAX_FAILS = int(env_num("VAULT_MAX_FAILS", 5))
LOCK_SECONDS = int(env_num("VAULT_LOCK_MINUTES", 15) * 60)
MAX_UPLOAD = int(env_num("VAULT_MAX_UPLOAD_GB", 0) * 1024**3)   # 0 — без ограничения
MIN_FREE = int(env_num("VAULT_MIN_FREE_GB", 1) * 1024**3)       # сколько места всегда оставлять

MAX_LIST = 5000            # максимум элементов в одной папке
MAX_WALK = 2000            # максимум результатов find/tree
CAT_MAX_BYTES = 512 * 1024 # cat показывает файлы до 512 КБ
CHUNK_MAX = 64 * 1024 * 1024
STAGING = FILES_DIR / ".vault-uploads"   # недокачанные загрузки (та же ФС, что и файлы)
STALE_UPLOAD = 24 * 3600

log = logging.getLogger("vault")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s vault %(levelname)s %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)


def _startup_checks() -> bool:
    if not SECRET_KEY:
        raise SystemExit("vault: не задан VAULT_SECRET_KEY. Запустите: python3 vaultctl.py init")
    if not FILES_DIR.is_dir():
        raise SystemExit(f"vault: папка с файлами не найдена: {FILES_DIR}")
    if not DB_PATH.exists():
        raise SystemExit(f"vault: нет базы пользователей {DB_PATH}. Запустите: python3 vaultctl.py init")
    if not os.access(DATA_DIR, os.W_OK):
        raise SystemExit(f"vault: нет прав на запись в {DATA_DIR}. Запустите: sudo python3 vaultctl.py fixperms")
    con = core.open_db(DB_PATH, create=True)
    try:
        if not con.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            raise SystemExit("vault: нет ни одного пользователя. Запустите: python3 vaultctl.py init")
    finally:
        con.close()
    writable = os.access(FILES_DIR, os.W_OK)
    if writable:
        STAGING.mkdir(exist_ok=True)
        for f in STAGING.glob("*.part"):  # после перезапуска старые загрузки не продолжить
            f.unlink(missing_ok=True)
    else:
        log.warning("files dir %s is read-only: uploads are disabled", FILES_DIR)
    return writable


WRITABLE = _startup_checks()
DUMMY_HASH = core.hash_password(secrets.token_hex(16))  # чтобы время ответа не выдавало, есть ли такой логин

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(
    SECRET_KEY=SECRET_KEY,
    SESSION_COOKIE_NAME="vault_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=env_bool("VAULT_COOKIE_SECURE"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
    MAX_CONTENT_LENGTH=64 * 1024,  # JSON-запросы; для кусков загрузки лимит поднимается отдельно
)
if env_bool("VAULT_TRUST_PROXY"):
    # Только за reverse proxy (Caddy/nginx), иначе клиент подделает свой IP.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")


# -------------------------------------------------------------- ошибки --

class HttpError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def not_found():
    return HttpError(404, "No such file or directory")


@app.errorhandler(HttpError)
def _http_error(e):
    return jsonify(error=str(e), **e.extra), e.status


@app.errorhandler(OSError)
def _os_error(e):
    if isinstance(e, FileNotFoundError):
        return jsonify(error="No such file or directory"), 404
    if isinstance(e, PermissionError):
        return jsonify(error="Permission denied (check file owner: vaultctl.py fixperms)"), 403
    if e.errno == errno.ENOSPC:
        return jsonify(error="No space left on device"), 507
    log.exception("os error")
    return jsonify(error=e.strerror or "I/O error"), 500


# ---------------------------------------------- заголовки и защита CSRF --

@app.before_request
def csrf_guard():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    # Свой заголовок нельзя отправить с чужого сайта без CORS — это отсекает CSRF.
    if request.headers.get("X-Vault") != "1":
        return jsonify(error="bad request"), 400
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        return jsonify(error="bad origin"), 403
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.path.startswith(("/api/", "/dl")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------ защита от перебора --

class LoginLimiter:
    """max_fails неудачных попыток с одного IP -> блокировка на lock_seconds."""

    def __init__(self, max_fails: int, lock_seconds: int):
        self.max_fails = max_fails
        self.lock_seconds = lock_seconds
        self._lock = threading.Lock()
        self._state = {}  # ip -> [попытки, время последней]

    def begin(self, ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            if len(self._state) > 10000:
                self._state = {k: v for k, v in self._state.items() if now - v[1] < self.lock_seconds}
            count, last = self._state.get(ip, (0, now))
            if now - last >= self.lock_seconds:
                count = 0
            if count >= self.max_fails:
                return int(self.lock_seconds - (now - last)) + 1
            self._state[ip] = [count + 1, now]  # засчитываем сразу — параллельные запросы не обойдут
            return 0

    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            count, last = self._state.get(ip, (0, 0))
            return count >= self.max_fails and now - last < self.lock_seconds

    def remaining(self, ip: str) -> int:
        with self._lock:
            return max(0, self.max_fails - self._state.get(ip, (0, 0))[0])

    def success(self, ip: str) -> None:
        with self._lock:
            self._state.pop(ip, None)


limiter = LoginLimiter(MAX_FAILS, LOCK_SECONDS)
bad_links = LoginLimiter(30, 15 * 60)  # перебор токенов публичных ссылок
hash_slots = threading.BoundedSemaphore(2)  # не больше двух scrypt одновременно


# ------------------------------------------------------ пользователи/сессии --

def db():
    if "db" not in g:
        g.db = core.open_db(DB_PATH)
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def current_user():
    if "user" not in g:
        user = None
        uid, ver = session.get("uid"), session.get("ver")
        if isinstance(uid, int):
            row = core.get_user_by_id(db(), uid)
            if row is not None and row["ver"] == ver:
                user = row
        g.user = user
    return g.user


def has(user, perm: str) -> bool:
    return perm in user["perms"] or "a" in user["perms"]


def user_root(user) -> Path:
    home = user["home"]
    if not home:
        return FILES_DIR
    try:
        root = FILES_DIR.joinpath(*home.split("/")).resolve(strict=True)
    except (OSError, RuntimeError):
        raise HttpError(404, f"your home folder /{home} does not exist")
    if not inside(root, FILES_DIR) or not root.is_dir():
        raise HttpError(404, f"your home folder /{home} does not exist")
    return root


def get_root() -> Path:
    """Корень, который видит текущий пользователь: весь files/ или его папка."""
    if "root" not in g:
        g.root = user_root(g.user)
    return g.root


def need(perms: str = ""):
    """Декоратор: нужен вход и хотя бы одно из прав perms (администратору можно всё)."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                return jsonify(error="not logged in"), 401
            if perms and not any(has(user, p) for p in perms):
                return jsonify(error="Permission denied"), 403
            return view(*args, **kwargs)
        return wrapper
    return deco


def json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def client_ip() -> str:
    return request.remote_addr or "unknown"


# ------------------------------------------------------------ файлы/пути --

def is_hidden(name: str) -> bool:
    return name.startswith(".") and not SHOW_HIDDEN


def inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def clean_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\x00" in name or len(name.encode()) > 255:
        raise HttpError(400, f"invalid name: {name!r}")
    if is_hidden(name) or name == STAGING.name:
        raise HttpError(400, f"names starting with '.' are not allowed: {name}")
    return name


def split_rel(rel: str) -> list:
    parts = [p for p in (rel or "").split("/") if p not in ("", ".")]
    for p in parts:
        if p == ".." or "\x00" in p or is_hidden(p) or p == STAGING.name:
            raise not_found()
    return parts


def resolve(rel: str) -> Path:
    """Путь из запроса -> реальный путь внутри корня пользователя (симлинки раскрываются,
    ведущие наружу — блокируются)."""
    root = get_root()
    try:
        real = root.joinpath(*split_rel(rel)).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise not_found()
    if not inside(real, root) or inside(real, STAGING):
        raise not_found()
    return real


def resolve_entry(rel: str) -> Path:
    """Сам элемент без раскрытия последнего симлинка — для rm и mv."""
    parts = split_rel(rel)
    if not parts:
        raise HttpError(400, "refusing to modify your home folder itself")
    parent = resolve("/".join(parts[:-1]))
    entry = parent / parts[-1]
    if not parent.is_dir() or not os.path.lexists(entry):
        raise not_found()
    return entry


def resolve_new(rel: str) -> Path:
    """Путь для нового элемента: родитель должен существовать."""
    raw = [p for p in (rel or "").split("/") if p not in ("", ".")]
    if not raw:
        raise HttpError(400, "missing name")
    parent = resolve("/".join(raw[:-1]))
    if not parent.is_dir():
        raise HttpError(400, "Not a directory")
    return parent / clean_name(raw[-1])


def make_dirs(base: Path, parts, limit: Path) -> Path:
    """mkdir -p внутри limit."""
    p = base
    for name in parts:
        p = p / clean_name(name)
        if os.path.lexists(p):
            real = p.resolve()
            if not inside(real, limit) or not real.is_dir():
                raise HttpError(409, f"File exists and is not a directory: {name}")
            p = real
        else:
            p.mkdir(mode=0o755)
    return p


def storage_rel(path: Path) -> str:
    """Путь относительно files/ (без раскрытия последнего симлинка) — так хранятся ссылки."""
    real = path.parent.resolve() / path.name
    try:
        return str(real.relative_to(FILES_DIR))
    except ValueError:
        return ""


def rel_of(path: Path) -> str:
    try:
        return str(path.relative_to(get_root()))
    except ValueError:
        return path.name


def entry_info(name: str, st: os.stat_result) -> dict:
    is_dir = stat.S_ISDIR(st.st_mode)
    return {
        "name": name,
        "type": "dir" if is_dir else "file",
        "size": None if is_dir else st.st_size,
        "mtime": int(st.st_mtime),
        "mode": stat.filemode(st.st_mode),
    }


def scan_dir(directory: Path, root: Path, limit: int = MAX_LIST):
    """Список (info, path, is_symlink) — папки первыми, потом файлы по имени."""
    items = []
    with os.scandir(directory) as it:
        for e in it:
            if is_hidden(e.name) or e.name == STAGING.name:
                continue
            try:
                link = e.is_symlink()
                if link and not inside(Path(e.path).resolve(strict=True), root):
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


def walk(directory: Path, root: Path, max_depth: int, rel=(), depth=0):
    """Рекурсивный обход в порядке tree: (части пути, info, path, depth)."""
    try:
        items = scan_dir(directory, root)
    except OSError:
        if depth == 0:
            raise
        return
    for info, path, link in items:
        parts = rel + (info["name"],)
        yield parts, info, path, depth
        if info["type"] == "dir" and not link and depth + 1 < max_depth:
            yield from walk(path, root, max_depth, parts, depth + 1)


def norm(rel: str) -> str:
    return "/".join(split_rel(rel))


def content_disposition(filename: str) -> str:
    fallback = filename.encode("ascii", "ignore").decode().replace('"', "").replace("\\", "") or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def human(n: int) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return str(n)


# --------------------------------------------------------------- страницы --

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html", max_age=0)


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


# ------------------------------------------------------------ вход/выход --

@app.get("/api/me")
def me():
    user = current_user()
    data = {"authed": user is not None, "host": HOST}
    if user is None:
        return jsonify(data)
    data.update(user=user["name"], perms=core.fmt_perms(user["perms"]), home=user["home"],
                prev_login=session.get("prev"), session_hours=SESSION_HOURS)
    try:
        root = get_root()
        files = dirs = total = 0
        for _parts, info, _path, _d in walk(root, root, 32):
            if info["type"] == "dir":
                dirs += 1
            else:
                files += 1
                total += info["size"]
            if files + dirs >= 50000:
                data["stats_truncated"] = True
                break
        data.update(files=files, dirs=dirs, total=total)
        if has(user, "w"):
            data["free"] = shutil.disk_usage(FILES_DIR).free
    except HttpError as e:
        data["home_error"] = str(e)
    return jsonify(data)


@app.post("/api/login")
def login():
    ip = client_ip()
    wait = limiter.begin(ip)
    if wait:
        log.warning("login blocked (locked) ip=%s", ip)
        return jsonify(error="locked", retry_after=wait), 429
    payload = json_body()
    name = str(payload.get("username", "")).strip().lower()[:64]
    password = payload.get("password")
    if not isinstance(password, str) or len(password) > 1024:
        password = ""
    user = core.get_user(db(), name) if core.USERNAME_RE.match(name) else None
    with hash_slots:
        ok = core.verify_password(password, user["pw"] if user else DUMMY_HASH) and user is not None
    if not ok:
        log.warning("login failed user=%s ip=%s", name[:32], ip)
        time.sleep(0.3)
        return jsonify(error="denied", attempts_left=limiter.remaining(ip)), 401
    limiter.success(ip)
    session.clear()
    session.permanent = True
    session.update(uid=user["id"], ver=user["ver"],
                   prev=[user["last_login"], user["last_ip"]] if user["last_login"] else None)
    core.record_login(db(), user["id"], ip)
    log.info("login ok user=%s ip=%s", user["name"], ip)
    return jsonify(ok=True, user=user["name"], host=HOST)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.post("/api/passwd")
@need()
def api_passwd():
    payload = json_body()
    me_ = g.user
    target = str(payload.get("user") or me_["name"]).strip().lower()
    if target != me_["name"]:
        if not has(me_, "a"):
            raise HttpError(403, "Permission denied")
    else:
        ip = client_ip()
        wait = limiter.begin(ip)
        if wait:
            raise HttpError(429, "too many attempts", retry_after=wait)
        with hash_slots:
            if not core.verify_password(str(payload.get("current", "")), me_["pw"]):
                raise HttpError(403, "current password is incorrect")
        limiter.success(ip)
    try:
        user = core.update_user(db(), target, password=str(payload.get("new", "")))
    except ValueError as e:
        raise HttpError(400, str(e))
    if target == me_["name"]:
        session["ver"] = user["ver"]  # себя не разлогиниваем
    log.info("passwd by=%s user=%s", me_["name"], target)
    return jsonify(ok=True)


# ----------------------------------------------------------- просмотр --

@app.get("/api/ls")
@need("rw")
def api_ls():
    rel = request.args.get("path", "")
    target = resolve(rel)
    if target.is_dir():
        return jsonify(kind="dir", path=norm(rel), entries=[i for i, _p, _l in scan_dir(target, get_root())])
    name = norm(rel).rsplit("/", 1)[-1]
    return jsonify(kind="file", path=norm(rel), entry=entry_info(name, target.stat()))


@app.get("/api/stat")
@need("rw")
def api_stat():
    rel = request.args.get("path", "")
    target = resolve(rel)
    name = norm(rel).rsplit("/", 1)[-1] or (g.user["home"].rsplit("/", 1)[-1] if g.user["home"] else HOST)
    return jsonify(entry_info(name, target.stat()))


@app.get("/api/df")
@need("rw")
def api_df():
    du = shutil.disk_usage(FILES_DIR)
    return jsonify(total=du.total, used=du.used, free=du.free)


@app.get("/api/cat")
@need("r")
def api_cat():
    target = resolve(request.args.get("path", ""))
    if target.is_dir():
        raise HttpError(400, "Is a directory")
    size = target.stat().st_size
    if size > CAT_MAX_BYTES:
        raise HttpError(400, f"file is too large to display ({size} bytes), use: get")
    data = target.read_bytes()
    if b"\x00" in data[:8192]:
        raise HttpError(400, "binary file, use: get")
    return jsonify(text=data.decode("utf-8", errors="replace"))


@app.get("/api/walk")
@need("rw")
def api_walk():
    """find (q=шаблон имени) и tree (depth=глубина)."""
    root = get_root()
    base = resolve(request.args.get("path", ""))
    if not base.is_dir():
        raise HttpError(400, "Not a directory")
    pattern = request.args.get("q", "").strip().casefold()
    if pattern and not any(c in pattern for c in "*?["):
        pattern = f"*{pattern}*"
    try:
        depth = max(1, min(int(request.args.get("depth", "32")), 32))
    except ValueError:
        depth = 32
    results, truncated = [], False
    for parts, info, _path, d in walk(base, root, depth):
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
    user = current_user()
    if user is None:
        return redirect("/")
    if not has(user, "r"):
        return jsonify(error="Permission denied: your account can't download"), 403
    target = resolve(rel)
    name = norm(rel).rsplit("/", 1)[-1] or (user["home"].rsplit("/", 1)[-1] if user["home"] else HOST)
    if target.is_dir():
        log.info("zip download user=%s dir=%s", user["name"], rel_of(target))
        return zip_response(zip_entries(target, name, get_root()), f"{name}.zip")
    if request.args.get("inline") == "1":
        return inline_response(target, name)
    if not range_continues():
        log.info("download user=%s file=%s", user["name"], rel_of(target))
    return file_response(target, name)


def range_continues() -> bool:
    """Запрос продолжает уже начатое скачивание (докачка), а не начинает новое."""
    rng = request.headers.get("Range", "")
    return bool(rng) and not re.match(r"^bytes=0-", rng.strip())


def file_response(target: Path, name: str):
    # conditional=True — поддержка Range: докачка и многопоточные загрузчики.
    return send_file(target, as_attachment=True, download_name=name, conditional=True, max_age=0)


# Типы, которые браузер может показать сам (превью). HTML/SVG никогда не отдаются inline.
INLINE_TYPES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "video/mp4", "video/webm", "video/ogg", "video/quicktime", "video/x-matroska",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/x-wav", "audio/flac", "audio/mp4", "audio/aac",
    "audio/webm", "application/pdf", "text/plain",
}


def inline_response(target: Path, name: str):
    mt = mimetypes.guess_type(name)[0]
    if mt not in INLINE_TYPES:
        return file_response(target, name)
    resp = send_file(target, mimetype=mt, as_attachment=False, download_name=name, conditional=True, max_age=0)
    resp.headers["Content-Disposition"] = content_disposition(name).replace("attachment", "inline", 1)
    if mt == "application/pdf":  # PDF показывается во встроенном окне превью на этом же сайте
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    else:
        resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; media-src 'self'"
    return resp


@app.get("/zip")
def zip_selected():
    """Несколько выбранных файлов/папок одним архивом: /zip?p=a.txt&p=photos"""
    user = current_user()
    if user is None:
        return redirect("/")
    if not has(user, "r"):
        return jsonify(error="Permission denied: your account can't download"), 403
    paths = request.args.getlist("p")
    if not paths or len(paths) > 1000:
        raise HttpError(400, "nothing selected")
    entries = []
    for rel in paths:
        target = resolve(rel)
        name = norm(rel).rsplit("/", 1)[-1] or HOST
        entries += zip_entries(target, name, get_root()) if target.is_dir() else [(name, target, "file")]
    name = re.sub(r"[^\w .()-]", "_", request.args.get("name", "")).strip() or "download"
    log.info("zip download user=%s items=%d", user["name"], len(paths))
    return zip_response(entries, f"{name}.zip")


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


def zip_entries(base: Path, name: str, root: Path) -> list:
    """Содержимое папки для архива: [(имя в архиве, путь, тип)]."""
    return [("/".join((name,) + parts), path, info["type"]) for parts, info, path, _d in walk(base, root, 64)]


def zip_response(items: list, filename: str) -> Response:
    """Отдаёт zip-архив «на лету», без временных файлов и без сжатия."""

    def generate():
        sink = _ZipSink()
        with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for arcname, path, kind in items:
                try:
                    zi = zipfile.ZipInfo.from_file(path, arcname, strict_timestamps=False)
                    if kind == "dir":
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
    resp.headers["Content-Disposition"] = content_disposition(filename)
    return resp


# --------------------------------------------------------------- загрузка --
# Файл загружается кусками (до 64 МБ): POST /api/upload -> PUT .../<id>?offset=N ... -> POST .../done.
# Кусок можно повторить с тем же offset — так переживаются обрывы связи.

class Uploads:
    def __init__(self):
        self.lock = threading.Lock()
        self.move_lock = threading.Lock()
        self.items = {}

    def reserved(self) -> int:
        with self.lock:
            return sum(max(0, it["size"] - it["offset"]) for it in self.items.values())

    def cleanup(self) -> None:
        now = time.time()
        with self.lock:
            for key in [k for k, it in self.items.items() if now - it["t"] > STALE_UPLOAD]:
                self.items.pop(key)["part"].unlink(missing_ok=True)
            active = {it["part"].name for it in self.items.values()}
        try:
            for f in STAGING.glob("*.part"):
                if f.name not in active and now - f.stat().st_mtime > STALE_UPLOAD:
                    f.unlink(missing_ok=True)
        except OSError:
            pass


uploads = Uploads()


def get_upload(uid: str) -> dict:
    it = uploads.items.get(uid)
    if it is None or it["uid"] != g.user["id"]:
        raise HttpError(404, "upload not found (expired?)")
    return it


def free_name(parent: Path, name: str) -> Path:
    """'photo.jpg' -> 'photo (1).jpg', 'backup.tar.gz' -> 'backup (1).tar.gz'."""
    i = name.find(".", 1)
    stem, ext = (name[:i], name[i:]) if i > 0 else (name, "")
    for n in range(1, 10000):
        candidate = parent / f"{stem} ({n}){ext}"
        if not os.path.lexists(candidate):
            return candidate
    raise HttpError(409, "too many files with this name")


def move_into_place(src: Path, dst: Path) -> None:
    try:
        os.replace(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        shutil.move(src, dst)  # другая файловая система (например, примонтированный диск)


@app.post("/api/upload")
@need("w")
def upload_start():
    if not WRITABLE:
        raise HttpError(503, "storage is read-only")
    p = json_body()
    try:
        size = int(p.get("size"))
    except (TypeError, ValueError):
        raise HttpError(400, "bad size")
    if size < 0:
        raise HttpError(400, "bad size")
    if MAX_UPLOAD and size > MAX_UPLOAD:
        raise HttpError(413, f"file is too large (limit {human(MAX_UPLOAD)})")
    parts = [x for x in str(p.get("name", "")).split("/") if x not in ("", ".")]
    if not parts or len(parts) > 32:
        raise HttpError(400, "bad file name")
    for x in parts:
        clean_name(x)
    dest_dir = resolve(str(p.get("dir", "")))
    if not dest_dir.is_dir():
        raise HttpError(400, "Not a directory")
    uploads.cleanup()
    free = shutil.disk_usage(FILES_DIR).free
    if size > free - uploads.reserved() - MIN_FREE:
        raise HttpError(507, f"not enough free space on the server ({human(max(0, free - MIN_FREE))} available)")
    mtime = p.get("mtime")
    mtime = int(mtime) if isinstance(mtime, (int, float)) and 0 < mtime < 2**33 else None
    uid = secrets.token_urlsafe(18)
    part = STAGING / f"{uid}.part"
    part.touch()
    with uploads.lock:
        uploads.items[uid] = {
            "id": uid, "uid": g.user["id"], "dir": dest_dir, "parts": parts, "size": size, "offset": 0,
            "mtime": mtime, "overwrite": bool(p.get("overwrite")) and has(g.user, "d"),
            "part": part, "t": time.time(), "lock": threading.Lock(),
        }
    return jsonify(id=uid, offset=0, chunk=CHUNK_MAX)


@app.put("/api/upload/<uid>")
@need("w")
def upload_chunk(uid):
    it = get_upload(uid)
    try:
        offset = int(request.args.get("offset", "-1"))
    except ValueError:
        offset = -1
    length = request.content_length
    if length is None:
        raise HttpError(411, "Content-Length required")
    if length > CHUNK_MAX:
        raise HttpError(413, "chunk is too large")
    with it["lock"]:
        current = it["part"].stat().st_size
        if offset < 0 or offset > current:
            raise HttpError(409, "offset mismatch", offset=current)
        if offset + length > it["size"]:
            raise HttpError(400, "chunk exceeds the declared file size")
        request.max_content_length = CHUNK_MAX
        stream = request.stream
        written = 0
        with open(it["part"], "r+b") as f:
            f.truncate(offset)  # повтор куска: отбрасываем то, что могло дописаться в прошлый раз
            f.seek(offset)
            while written < length:
                buf = stream.read(min(1024 * 1024, length - written))
                if not buf:
                    break
                f.write(buf)
                written += len(buf)
        it["offset"] = offset + written
        it["t"] = time.time()
    if written != length:
        raise HttpError(400, "incomplete chunk", offset=it["offset"])
    return jsonify(offset=it["offset"])


@app.post("/api/upload/<uid>/done")
@need("w")
def upload_done(uid):
    it = get_upload(uid)
    with it["lock"]:
        have = it["part"].stat().st_size
        if have != it["size"]:
            raise HttpError(409, "upload is incomplete", offset=have)
        if not it["dir"].is_dir():
            raise HttpError(409, "destination folder was removed")
        renamed = overwritten = False
        with uploads.move_lock:
            parent = make_dirs(it["dir"], it["parts"][:-1], get_root())
            dest = parent / it["parts"][-1]
            if os.path.lexists(dest):
                if it["overwrite"] and dest.is_file() and not dest.is_symlink():
                    overwritten = True
                else:
                    dest = free_name(parent, dest.name)
                    renamed = True
            move_into_place(it["part"], dest)
        os.chmod(dest, 0o644)
        if it["mtime"]:
            os.utime(dest, (time.time(), it["mtime"]))
    with uploads.lock:
        uploads.items.pop(uid, None)
    log.info("upload user=%s file=%s size=%d%s", g.user["name"], rel_of(dest), it["size"],
             " (overwrite)" if overwritten else "")
    return jsonify(name=dest.name, path=rel_of(dest), renamed=renamed, overwritten=overwritten)


@app.delete("/api/upload/<uid>")
@need("w")
def upload_cancel(uid):
    it = get_upload(uid)
    with uploads.lock:
        uploads.items.pop(uid, None)
    with it["lock"]:
        it["part"].unlink(missing_ok=True)
    return jsonify(ok=True)


# ------------------------------------------------ изменение: mkdir, rm, mv --

@app.post("/api/mkdir")
@need("w")
def api_mkdir():
    p = json_body()
    rel = str(p.get("path", ""))
    raw = [x for x in rel.split("/") if x not in ("", ".")]
    if not raw:
        raise HttpError(400, "missing operand")
    if p.get("parents"):
        made = make_dirs(get_root(), raw, get_root())
    else:
        made = resolve_new(rel)
        if os.path.lexists(made):
            raise HttpError(409, "File exists")
        made.mkdir(mode=0o755)
    log.info("mkdir user=%s dir=%s", g.user["name"], rel_of(made))
    return jsonify(ok=True)


@app.post("/api/rm")
@need("d")
def api_rm():
    p = json_body()
    entry = resolve_entry(str(p.get("path", "")))
    store_path = storage_rel(entry)
    if entry.is_symlink() or not entry.is_dir():
        entry.unlink()
    elif p.get("recursive"):
        shutil.rmtree(entry)
    else:
        raise HttpError(409, "Is a directory (use rm -r)")
    core.share_paths_removed(db(), store_path)
    log.info("rm user=%s path=%s", g.user["name"], rel_of(entry))
    return jsonify(ok=True)


@app.post("/api/mv")
@need("d")
def api_mv():
    p = json_body()
    src = resolve_entry(str(p.get("src", "")))
    dst_rel = str(p.get("dst", ""))
    try:
        existing = resolve(dst_rel)
    except HttpError:
        existing = None
    if existing is not None and existing.is_dir() and not p.get("rename"):
        dest = existing / src.name          # mv файл папка/  -> внутрь папки
    else:
        dest = resolve_new(dst_rel)         # mv старое новое -> переименование
    if os.path.lexists(dest):
        raise HttpError(409, f"File exists: {dest.name}")
    if src.is_dir() and not src.is_symlink() and inside(dest.parent.resolve(), src.resolve()):
        raise HttpError(400, "cannot move a folder into itself")
    old_store = storage_rel(src)
    move_into_place(src, dest)
    core.share_paths_moved(db(), old_store, storage_rel(dest))
    log.info("mv user=%s %s -> %s", g.user["name"], rel_of(src), rel_of(dest))
    return jsonify(ok=True, path=rel_of(dest))


# ------------------------------------------------------- пользователи --

def user_json(u) -> dict:
    return {"name": u["name"], "perms": core.fmt_perms(u["perms"]), "home": u["home"],
            "created": u["created"], "last_login": u["last_login"], "last_ip": u["last_ip"]}


def ensure_home(home: str) -> None:
    if home:
        make_dirs(FILES_DIR, home.split("/"), FILES_DIR)


@app.get("/api/users")
@need("a")
def api_users():
    return jsonify(users=[user_json(u) for u in core.list_users(db())])


@app.post("/api/users")
@need("a")
def api_useradd():
    p = json_body()
    try:
        user = core.create_user(db(), str(p.get("name", "")), str(p.get("password", "")),
                                str(p.get("perms", "r")), str(p.get("home", "")))
    except ValueError as e:
        raise HttpError(400, str(e))
    ensure_home(user["home"])
    log.info("useradd by=%s user=%s perms=%s home=/%s", g.user["name"], user["name"], user["perms"], user["home"])
    return jsonify(user=user_json(user))


@app.patch("/api/users/<name>")
@need("a")
def api_usermod(name):
    p = json_body()
    fields = {k: str(p[k]) for k in ("perms", "home", "password") if k in p}
    if not fields:
        raise HttpError(400, "nothing to change")
    try:
        user = core.update_user(db(), name, **fields)
    except ValueError as e:
        raise HttpError(400, str(e))
    ensure_home(user["home"])
    if user["id"] == g.user["id"] and "password" in fields:
        session["ver"] = user["ver"]
    log.info("usermod by=%s user=%s fields=%s", g.user["name"], user["name"], ",".join(fields))
    return jsonify(user=user_json(user))


@app.delete("/api/users/<name>")
@need("a")
def api_userdel(name):
    if name.strip().lower() == g.user["name"]:
        raise HttpError(400, "you cannot delete yourself")
    try:
        core.delete_user(db(), name)
    except ValueError as e:
        raise HttpError(400, str(e))
    log.info("userdel by=%s user=%s", g.user["name"], name)
    return jsonify(ok=True)


# ------------------------------------------------------- публичные ссылки --
# /s/<token> — скачивание без входа. Ссылка работает, пока:
#   не истёк срок, не исчерпан лимит скачиваний, а у автора ещё есть права r и s.

# Без «telegram»: превью Telegram приходят как «TelegramBot» (ловится по «bot»), а встроенный браузер
# Telegram на Android пишет «Telegram-Android» — это человек, открывший ссылку, ему нужен файл.
BOT_UA = re.compile(r"bot|crawl|spider|preview|facebookexternalhit|whatsapp|slack|discord|"
                    r"skype|viber|vkshare|embedly|iframely|linkedin", re.I)
RESUME_WINDOW = 6 * 3600  # сколько можно докачивать одноразовую ссылку после начала скачивания


def to_user_rel(store_path: str, user):
    """Путь относительно files/ -> путь, как его видит пользователь (или None, если вне его папки)."""
    home = user["home"]
    if not home:
        return store_path
    if store_path == home:
        return ""
    if store_path.startswith(home + "/"):
        return store_path[len(home) + 1:]
    return None


def share_json(s, user) -> dict:
    return {
        "token": s["token"], "path": to_user_rel(s["path"], user), "name": s["path"].rsplit("/", 1)[-1] or HOST,
        "type": "dir" if FILES_DIR.joinpath(*s["path"].split("/")).is_dir() else "file",
        "owner": s["owner"] if "owner" in s.keys() else None, "created": s["created"], "expires": s["expires"],
        "max_downloads": s["max_downloads"], "downloads": s["downloads"], "last_download": s["last_download"],
        "url": f"{request.host_url}s/{s['token']}",
    }


def can_share(user) -> bool:
    return has(user, "s") and has(user, "r")


@app.post("/api/shares")
@need("s")
def api_share_create():
    if not can_share(g.user):
        raise HttpError(403, "Permission denied")
    p = json_body()
    target = resolve(str(p.get("path", "")))
    expires_in, max_dl = p.get("expires_in"), p.get("max_downloads")
    if expires_in is not None and not (isinstance(expires_in, int) and 60 <= expires_in <= 10 * 365 * 86400):
        raise HttpError(400, "bad expiry")
    if max_dl is not None and not (isinstance(max_dl, int) and 1 <= max_dl <= 1_000_000):
        raise HttpError(400, "bad download limit")
    store = str(target.relative_to(FILES_DIR)) if target != FILES_DIR else ""
    share = core.create_share(db(), store, g.user["id"],
                              int(time.time()) + expires_in if expires_in else None, max_dl)
    log.info("share create user=%s path=/%s expires_in=%s max=%s", g.user["name"], store, expires_in, max_dl)
    data = share_json(share, g.user)
    data["owner"] = g.user["name"]
    return jsonify(data)


@app.get("/api/shares")
@need("s")
def api_share_list():
    path = request.args.get("path")
    store = None
    if path is not None:
        target = resolve(path)
        store = str(target.relative_to(FILES_DIR)) if target != FILES_DIR else ""
    rows = core.list_shares(db(), uid=None if has(g.user, "a") else g.user["id"], path=store)
    return jsonify(shares=[share_json(s, g.user) for s in rows])


@app.delete("/api/shares/<token>")
@need("s")
def api_share_delete(token):
    share = core.get_share(db(), token)
    if share is None or (share["uid"] != g.user["id"] and not has(g.user, "a")):
        raise HttpError(404, "link not found")
    core.delete_share(db(), token)
    log.info("share revoke user=%s path=/%s", g.user["name"], share["path"])
    return jsonify(ok=True)


def share_page(status: int, title: str, body: str, meta: str = "") -> Response:
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow"><meta name="color-scheme" content="dark">'
        f"<title>{html.escape(title)}</title>{meta}"
        '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">'
        '<link rel="stylesheet" href="/static/share.css"></head>'
        f"<body><main>{body}</main></body></html>"
    )
    return Response(page, status=status, mimetype="text/html")


def gone_page(status: int = 410) -> Response:
    url = html.escape(request.url)
    return share_page(status, "Link expired", (
        f'<p class="cmd"><span class="p">$</span> wget {url}</p>'
        '<p class="err">ERROR: this link has expired or was removed.</p>'
        '<p class="dim">Ask the person who sent it to share the file again.</p>'))


def resolve_storage(path: str, root: Path) -> Path:
    try:
        real = FILES_DIR.joinpath(*split_rel(path)).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise not_found()
    if not inside(real, root) or inside(real, STAGING):
        raise not_found()
    return real


@app.route("/s/<token>", methods=["GET", "HEAD"])
def public_share(token):
    ip = client_ip()
    if bad_links.blocked(ip):
        return gone_page(429)
    share = core.get_share(db(), token) if re.fullmatch(r"[\w-]{8,64}", token) else None
    if share is None:
        bad_links.begin(ip)
        return gone_page(404)
    now = int(time.time())
    owner = core.get_user_by_id(db(), share["uid"])
    if (share["expires"] and now > share["expires"]) or owner is None or not can_share(owner):
        return gone_page()
    try:
        root = user_root(owner)
        target = resolve_storage(share["path"], root)
    except HttpError:
        return gone_page()
    name = share["path"].rsplit("/", 1)[-1] or HOST
    is_dir = target.is_dir()
    g.user = owner

    if BOT_UA.search(request.headers.get("User-Agent", "")):
        # превью для мессенджеров — не считается скачиванием
        desc = "folder · downloads as .zip" if is_dir else f"{human(target.stat().st_size)} · shared file"
        meta = (f'<meta property="og:title" content="{html.escape(name)}">'
                f'<meta property="og:description" content="{html.escape(desc)}">'
                f'<meta property="og:site_name" content="{html.escape(HOST)}">')
        return share_page(200, name, f'<p class="cmd"><span class="p">$</span> wget {html.escape(request.url)}</p>'
                                     f'<p><b>{html.escape(name)}</b> <span class="dim">· {html.escape(desc)}</span></p>', meta)

    limit, used, last = share["max_downloads"], share["downloads"], share["last_download"]
    available = limit is None or used < limit
    resuming_ok = bool(last) and now - last < RESUME_WINDOW and (limit is None or used <= limit)
    if request.method == "GET" and not range_continues():
        cur = db().execute(
            "UPDATE shares SET downloads = downloads + 1, last_download = ? "
            "WHERE token = ? AND (max_downloads IS NULL OR downloads < max_downloads)", (now, token))
        if cur.rowcount == 0:
            return gone_page()
        log.info("share download link=%s… path=/%s by=%s ip=%s", token[:6], share["path"], owner["name"], ip)
    elif not (available or resuming_ok):
        return gone_page()

    if is_dir:
        return zip_response(zip_entries(target, name, root), f"{name}.zip")
    return file_response(target, name)


# ------------------------------------------------------- Telegram-бот --

@app.get("/api/telegram")
@need()
def api_telegram():
    bot = core.tg_bot_username()
    linked = [{"name": r["tg_name"] or str(r["tg_id"]), "since": r["linked"]}
              for r in core.tg_links_for(db(), g.user["id"])]
    return jsonify(configured=bool(bot), bot=bot, linked=linked)


@app.post("/api/telegram")
@need()
def api_telegram_link():
    bot = core.tg_bot_username()
    if not bot:
        raise HttpError(503, "Telegram bot is not configured on this server (admin: python3 vaultctl.py telegram)")
    code = core.tg_new_code(db(), g.user["id"])
    log.info("telegram link code issued user=%s", g.user["name"])
    return jsonify(url=core.tg_deep_link(code), code=code, bot=bot, expires=core.TG_CODE_TTL)


@app.delete("/api/telegram")
@need()
def api_telegram_unlink():
    n = core.tg_unlink_user(db(), g.user["id"])
    log.info("telegram unlink user=%s accounts=%d", g.user["name"], n)
    return jsonify(ok=True, removed=n)


if __name__ == "__main__":
    # Локальный запуск для проверки. На сервере используйте gunicorn (см. README).
    app.run(host=os.environ.get("VAULT_BIND", "127.0.0.1"), port=int(os.environ.get("VAULT_PORT", "8000")),
            threaded=True)
