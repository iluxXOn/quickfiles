"""vault — приватное файлохранилище с интерфейсом в стиле терминала Linux.

Файлы лежат в VAULT_FILES_DIR (по умолчанию ./files), пользователи — в SQLite (./data/vault.db).
Права пользователей: r — скачивание, w — загрузка и создание папок, d — удаление и
переименование, a — администратор. Пользователя можно ограничить своей папкой (home).
"""
import errno
import fnmatch
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import shutil
import threading
import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlparse

from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory, session
from werkzeug.datastructures import ContentRange
from werkzeug.wsgi import ClosingIterator
from werkzeug.http import is_resource_modified
from werkzeug.middleware.proxy_fix import ProxyFix

import vaultctl as core
from i18n import LANGS, M, Size, norm_lang, tr

core.load_env_into_os()

import storage  # noqa: E402 — после загрузки .env
import vaultcrypt  # noqa: E402
from vaultcrypt import CryptoError  # noqa: E402
from storage import (  # noqa: E402
    FILES_DIR, STAGING, HttpError, clean_label, clean_name, entry_info, free_name, inside, make_dirs,
    move_into_place, norm, not_found, scan_dir, split_rel, storage_rel, user_root, walk,
)
os.umask(0o022)  # загруженные файлы: 644, папки: 755


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


DATA_DIR = core.data_dir().resolve()
DB_PATH = DATA_DIR / "vault.db"
SECRET_KEY = os.environ.get("VAULT_SECRET_KEY", "").strip()
HOST = os.environ.get("VAULT_HOSTNAME", "vault")
SESSION_HOURS = env_num("VAULT_SESSION_HOURS", 12)
MAX_FAILS = int(env_num("VAULT_MAX_FAILS", 5))
LOCK_SECONDS = int(env_num("VAULT_LOCK_MINUTES", 15) * 60)
MAX_UPLOAD = int(env_num("VAULT_MAX_UPLOAD_GB", 0) * 1024**3)   # 0 — без ограничения
MIN_FREE = int(env_num("VAULT_MIN_FREE_GB", 1) * 1024**3)       # сколько места всегда оставлять

MAX_WALK = 2000            # максимум результатов find/tree
CAT_MAX_BYTES = 512 * 1024 # cat показывает файлы до 512 КБ
CHUNK_MAX = 64 * 1024 * 1024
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
    con = core.open_db(DB_PATH)
    try:
        state = vaultcrypt.setup(con, create=writable)
    finally:
        con.close()
    if state == "ok":
        log.info("encryption: key %s loaded%s", vaultcrypt.STATE["key_id"],
                 "" if vaultcrypt.encrypt_new() else " (VAULT_ENCRYPTION=off: new files are stored unencrypted)")
    elif state != "off":
        log.error("encryption: %s. Encrypted files cannot be opened until the key file is restored.",
                  vaultcrypt.STATE["message"])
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

def drain_body() -> None:
    """Дочитать тело запроса, если отвечаем ошибкой, не прочитав его (например, кусок загрузки
    с неверным offset). Иначе reverse proxy переиспользует «грязное» соединение и следующий
    запрос получит 502."""
    try:
        n = request.content_length or 0
        if 0 < n <= CHUNK_MAX:
            request.max_content_length = CHUNK_MAX
            while request.stream.read(1024 * 1024):
                pass
    except Exception:  # noqa: BLE001 — ответ об ошибке важнее
        pass


def req_lang() -> str:
    """Язык ответа: X-Lang от интерфейса сайта, иначе — язык браузера (страницы ссылок)."""
    if request.headers.get("X-Lang"):
        return norm_lang(request.headers["X-Lang"])
    return request.accept_languages.best_match(LANGS, default="en")


def err(message, status: int, **extra):
    """JSON-ответ с ошибкой на языке пользователя."""
    return jsonify(error=tr(message, req_lang()), **extra), status


@app.errorhandler(HttpError)
def _http_error(e):
    if request.method in ("PUT", "POST"):
        drain_body()
    return err(e.message, e.status, **e.extra)


@app.errorhandler(OSError)
def _os_error(e):
    if isinstance(e, FileNotFoundError):
        return err("File or folder not found", 404)
    if isinstance(e, PermissionError):
        return err("No access to the file on the server (check the owner: vaultctl.py fixperms)", 403)
    if e.errno == errno.ENOSPC:
        return err("The server disk is full", 507)
    log.exception("os error")
    return jsonify(error=e.strerror or "I/O error"), 500


@app.errorhandler(CryptoError)
def _crypto_error(e):
    log.error("decryption failed: %s", e)
    return err("The file cannot be decrypted: the encryption key is missing or wrong, or the file is damaged", 503)


# ---------------------------------------------- заголовки и защита CSRF --

@app.before_request
def csrf_guard():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    # Свой заголовок нельзя отправить с чужого сайта без CORS — это отсекает CSRF.
    if request.headers.get("X-Vault") != "1":
        return err("Bad request", 400)
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        return err("Request from another site was rejected", 403)
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # чужой сайт не получит ссылку на наше окно и не вставит наши файлы к себе (<img>, <script>)
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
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

    def refund(self, ip: str) -> None:
        """Вернуть попытку: запрос отклонён до проверки пароля."""
        with self._lock:
            st = self._state.get(ip)
            if st and st[0] > 0:
                st[0] -= 1


class AccountThrottle:
    """Подбор пароля к одному аккаунту с разных адресов (блокировка по IP тут не помогает).
    После free неудачных попыток за window секунд — не чаще одной попытки в gap секунд.
    С адресов, откуда пользователь уже входил, ограничения нет: хозяина аккаунта так не заблокировать."""

    def __init__(self, free: int = 10, window: int = 3600, gap: int = 10):
        self.free, self.window, self.gap = free, window, gap
        self._lock = threading.Lock()
        self._state = {}  # имя -> [неудачи, время последней неудачи, время последней попытки]

    def wait(self, name: str) -> int:
        """0 — можно проверять пароль (попытка занята), иначе — сколько секунд подождать."""
        now = time.monotonic()
        with self._lock:
            st = self._state.get(name)
            if st is None or now - st[1] > self.window or st[0] < self.free:
                return 0
            left = self.gap - (now - st[2])
            if left > 0:
                return math.ceil(left)
            st[2] = now
            return 0

    def failed(self, name: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._state) > 10000:
                self._state = {k: v for k, v in self._state.items() if now - v[1] < self.window}
            st = self._state.get(name)
            if st is None or now - st[1] > self.window:
                st = self._state[name] = [0, now, now]
            st[0] += 1
            st[1] = st[2] = now   # пауза отсчитывается от последней неудачной попытки

    def success(self, name: str) -> None:
        with self._lock:
            self._state.pop(name, None)


class Slots:
    """Сколько тяжёлых запросов по публичным ссылкам идёт одновременно (с одного адреса и всего).
    Каждое скачивание занимает поток сервера, и без лимита пара десятков медленных скачиваний
    по одной ссылке заняла бы их все — сайт перестал бы отвечать."""

    def __init__(self, per_ip: int, total: int):
        self.per_ip, self.total = per_ip, total
        self._lock = threading.Lock()
        self._by_ip = {}
        self._used = 0

    def take(self, ip: str) -> bool:
        with self._lock:
            if self._used >= self.total or self._by_ip.get(ip, 0) >= self.per_ip:
                return False
            self._used += 1
            self._by_ip[ip] = self._by_ip.get(ip, 0) + 1
            return True

    def release(self, ip: str) -> None:
        with self._lock:
            self._used -= 1
            n = self._by_ip.get(ip, 0) - 1
            if n > 0:
                self._by_ip[ip] = n
            else:
                self._by_ip.pop(ip, None)


class Pending:
    """Начатое и не законченное: вход, где пароль уже верный, а код из приложения ещё не введён,
    или настройка приложения-аутентификатора. Живёт ttl секунд, даёт tries попыток ввести код."""

    def __init__(self, ttl: int = 300, tries: int = 5):
        self.ttl, self.tries = ttl, tries
        self._lock = threading.Lock()
        self._items = {}

    def add(self, **fields) -> str:
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            if len(self._items) > 2000:
                self._items = {k: v for k, v in self._items.items() if now - v["at"] < self.ttl}
                while len(self._items) > 2000:
                    self._items.pop(next(iter(self._items)))
            self._items[token] = dict(fields, at=now, failed=0)
        return token

    def get(self, token):
        if not isinstance(token, str):
            return None
        with self._lock:
            item = self._items.get(token)
            if item is not None and time.monotonic() - item["at"] >= self.ttl:
                del self._items[token]
                return None
            return item

    def failed(self, token) -> int:
        """Неверный код. Возвращает, сколько попыток осталось (0 — начинать заново)."""
        with self._lock:
            item = self._items.get(token)
            if item is None:
                return 0
            item["failed"] += 1
            left = self.tries - item["failed"]
            if left <= 0:
                del self._items[token]
            return max(0, left)

    def drop(self, token) -> bool:
        """Закончить. False — уже закончил другой (параллельный) запрос."""
        with self._lock:
            return self._items.pop(token, None) is not None if isinstance(token, str) else False


limiter = LoginLimiter(MAX_FAILS, LOCK_SECONDS)
bad_links = LoginLimiter(30, 15 * 60)  # перебор токенов публичных ссылок
accounts = AccountThrottle()
# подбор кода из приложения (пароль уже известен): после 5 ошибок — не чаще раза в минуту
code_throttle = AccountThrottle(free=5, window=6 * 3600, gap=60)
pending = Pending()
public_downloads = Slots(per_ip=3, total=10)   # скачивания по ссылкам /s/ и /t/ (у gunicorn 32 потока)
guest_uploads = Slots(per_ip=3, total=6)       # куски файлов от гостей по ссылкам передач
_hash_slots = threading.BoundedSemaphore(2)    # не больше двух scrypt одновременно


class hash_slot:
    """Очередь на проверку пароля. Если ждать слишком долго — сервер перегружен, отвечаем 503,
    а не держим поток."""

    def __enter__(self):
        if not _hash_slots.acquire(timeout=15):
            raise HttpError(503, "The server is busy, try again in a minute")

    def __exit__(self, *exc):
        _hash_slots.release()


def same_net(a, b) -> bool:
    """Тот же адрес. Для IPv6 — та же сеть /64: телефон меняет последние цифры адреса сам."""
    if not a or not b:
        return False
    try:
        x, y = ipaddress.ip_address(a), ipaddress.ip_address(b)
    except ValueError:
        return a == b
    if x.version != y.version:
        return False
    return (int(x) >> 64) == (int(y) >> 64) if x.version == 6 else x == y


def limit_concurrency(slots: Slots, busy):
    """Декоратор: не больше slots одновременных запросов; лишним — busy() (ответ 429).
    Место освобождается, когда ответ отдан целиком или соединение оборвалось."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if request.method not in ("GET", "PUT"):
                return view(*args, **kwargs)
            ip = client_ip()
            if not slots.take(ip):
                log.warning("too many parallel requests ip=%s path=%s", ip, request.path[:40])
                drain_body()
                return busy()
            try:
                resp = app.make_response(view(*args, **kwargs))
            except BaseException:
                slots.release(ip)
                raise
            released = False

            def done():
                nonlocal released
                if not released:
                    released = True
                    slots.release(ip)
            # Файл отдаётся потоком (direct_passthrough): сервер закрывает сам поток, а не ответ,
            # поэтому освобождаем место и при закрытии потока, и при закрытии ответа — что раньше.
            resp.response = ClosingIterator(resp.response, done)
            resp.call_on_close(done)
            return resp
        return wrapper
    return deco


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


SESSION_IDLE = int(SESSION_HOURS * 3600)


def current_session():
    """Сеанс из базы по токену в cookie. Выход или «Завершить сеанс» удаляет запись — cookie гаснет сразу."""
    if "sess" not in g:
        g.sess = None
        token = session.get("sid")
        if isinstance(token, str) and 20 <= len(token) <= 100:
            row = core.get_session(db(), token, SESSION_IDLE)
            if row is not None:
                ip = client_ip()
                if time.time() - row["seen"] >= 60 or row["ip"] != ip:
                    core.touch_session(db(), row["id"], ip)
                g.sess = row
    return g.sess


def current_user():
    if "user" not in g:
        sess = current_session()
        user = core.get_user_by_id(db(), sess["uid"]) if sess is not None else None
        if user is not None and "a" in user["perms"] and not core.totp_on(user):
            # администратор входит только с кодом из приложения. Сеанс без него (вход до обновления,
            # или права администратора выданы недавно) не действует; сайт просит войти и настроить код,
            # а после настройки такие сеансы завершаются (см. login_code).
            g.sess, g.need_2fa, user = None, True, None
        g.user = user
    return g.user


BROWSERS = (("YaBrowser/", "Yandex Browser"), ("Edg/", "Edge"), ("EdgA/", "Edge"), ("EdgiOS/", "Edge"),
            ("OPR/", "Opera"), ("SamsungBrowser/", "Samsung Internet"), ("Firefox/", "Firefox"),
            ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"),
            ("curl/", "curl"), ("Wget/", "wget"))
SYSTEMS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
           ("Mac OS X", "macOS"), ("Macintosh", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux"))


def short_agent(ua: str) -> str:
    """«Firefox · Windows» — чтобы в списке сеансов было понятно, что за устройство."""
    ua = ua or ""
    browser = next((name for key, name in BROWSERS if key in ua), "")
    system = next((name for key, name in SYSTEMS if key in ua), "")
    text = " · ".join(x for x in (browser, system) if x)
    return text or "".join(c for c in ua[:40] if c.isprintable())


def has(user, perm: str) -> bool:
    return perm in user["perms"] or "a" in user["perms"]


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
                drain_body()
                return err("You are not logged in", 401, **({"code": "2fa_required"} if g.get("need_2fa") else {}))
            if perms and not any(has(user, p) for p in perms):
                drain_body()
                return err("Permission denied", 403)
            return view(*args, **kwargs)
        return wrapper
    return deco


def json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def client_ip() -> str:
    return request.remote_addr or "unknown"


# ------------------------------------------------------------ файлы/пути --

def resolve(rel: str) -> Path:
    return storage.resolve(get_root(), rel)


def resolve_entry(rel: str) -> Path:
    return storage.resolve_entry(get_root(), rel)


def resolve_new(rel: str) -> Path:
    return storage.resolve_new(get_root(), rel)


def rel_of(path: Path) -> str:
    return storage.rel_to(path, get_root())


def content_disposition(filename: str) -> str:
    fallback = filename.encode("ascii", "ignore").decode().replace('"', "").replace("\\", "").strip()
    stem, dot, ext = fallback.rpartition(".")
    if not re.search(r"[A-Za-z0-9]", stem if dot else fallback):  # имя было не латиницей: «Отчёт.pdf» -> download.pdf
        fallback = "download" + (f".{ext}" if dot and ext else "")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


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
        if g.get("need_2fa"):
            data["reason"] = "2fa_required"
        return jsonify(data)
    prev = None
    if g.sess["prev"]:
        ts, _, ip = g.sess["prev"].partition("|")
        prev = [int(ts), ip or None] if ts.isdigit() else None
    data.update(user=user["name"], perms=core.fmt_perms(user["perms"]), home=user["home"],
                prev_login=prev, session_hours=SESSION_HOURS)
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
        data["home_error"] = e.text(req_lang())
    if has(user, "a"):
        data["encryption"] = encryption_brief()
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
    if user is None or not core.known_ip(db(), user["id"], ip):
        wait = accounts.wait(name)
        if wait:
            limiter.refund(ip)
            log.warning("login throttled (many failures for this account) user=%s ip=%s", name[:32], ip)
            return jsonify(error="account_locked", retry_after=wait), 429
    with hash_slot():
        ok = core.verify_password(password, user["pw"] if user else DUMMY_HASH) and user is not None
    if not ok:
        accounts.failed(name)
        log.warning("login failed user=%s ip=%s", name[:32], ip)
        time.sleep(0.3)
        return jsonify(error="denied", attempts_left=limiter.remaining(ip)), 401
    session.clear()
    if core.totp_on(user) or "a" in user["perms"]:
        # пароль верный, но нужен ещё код из приложения (администратор без него — сначала настройка).
        # Сброс счётчиков неудач — только после кода, иначе пароль открыл бы бесконечный подбор кода.
        limiter.refund(ip)
        secret = None if core.totp_on(user) else core.totp_new_secret()
        session["pend"] = pending.add(uid=user["id"], ver=user["ver"], secret=secret)
        log.info("login password ok, waiting for %s user=%s ip=%s", "code" if secret is None else "2fa setup", user["name"], ip)
        if secret is None:
            return jsonify(need="code")
        return jsonify(need="setup", **totp_setup_info(user["name"], secret))
    limiter.success(ip)
    accounts.success(name)
    return jsonify(finish_login(user, ip))


def finish_login(user, ip: str) -> dict:
    con = db()
    core.prune_sessions(con, SESSION_IDLE)
    prev = f"{user['last_login']}|{user['last_ip'] or ''}" if user["last_login"] else None
    token = core.create_session(con, user["id"], ip, short_agent(request.headers.get("User-Agent", "")), prev)
    session.clear()
    session.permanent = True
    session["sid"] = token
    core.record_login(con, user["id"], ip)
    log.info("login ok user=%s ip=%s", user["name"], ip)
    return {"ok": True, "user": user["name"], "host": HOST}


@app.post("/api/login/code")
def login_code():
    """Второй шаг входа: код из приложения или запасной код (а для администратора без кода —
    первый код из только что настроенного приложения)."""
    ip = client_ip()
    token = session.get("pend")
    item = pending.get(token)
    if item is None:
        return jsonify(error="expired"), 401
    wait = limiter.begin(ip)
    if wait:
        return jsonify(error="locked", retry_after=wait), 429
    wait = code_throttle.wait(item["uid"])
    if wait:
        limiter.refund(ip)
        return jsonify(error="account_locked", retry_after=wait), 429
    con = db()
    user = core.get_user_by_id(con, item["uid"])
    if user is None or user["ver"] != item["ver"]:   # пользователя удалили или сменили пароль
        pending.drop(token)
        session.pop("pend", None)
        limiter.refund(ip)
        return jsonify(error="expired"), 401
    code = str(json_body().get("code", ""))[:64]
    counter = None
    if item["secret"]:
        counter = core.totp_match(item["secret"], code)
        kind = "setup" if counter is not None else None
    else:
        kind = core.totp_check(con, user["id"], code)
    if kind is None:
        left = pending.failed(token)
        code_throttle.failed(user["id"])
        log.warning("login code wrong user=%s ip=%s", user["name"], ip)
        time.sleep(0.3)
        if not left:
            session.pop("pend", None)
            return jsonify(error="expired", too_many=True), 401
        return jsonify(error="bad_code", attempts_left=min(left, limiter.remaining(ip))), 401
    if not pending.drop(token):   # тот же вход уже завершил параллельный запрос
        return jsonify(error="expired"), 401
    codes = None
    if kind == "setup":
        codes = core.totp_enable(con, user["id"], item["secret"], counter)
        # сеансы, открытые без кода (до обновления или до выдачи прав администратора), больше не нужны
        ended = core.end_sessions(con, user["id"])
        log.info("2fa enabled user=%s ip=%s (at login, %d old sessions ended)", user["name"], ip, ended)
    elif kind == "recovery":
        log.warning("login with a recovery code user=%s ip=%s", user["name"], ip)
    limiter.success(ip)
    accounts.success(user["name"])
    code_throttle.success(user["id"])
    data = finish_login(core.get_user_by_id(con, user["id"]), ip)
    if codes:
        data["recovery_codes"] = codes
    if kind == "recovery":
        data["recovery_left"] = core.recovery_left(core.get_user_by_id(con, user["id"]))
    return jsonify(data)


def qr_rows(text: str):
    """QR-код строками из 0 и 1 (рисует браузер). None — нет библиотеки segno: тогда только ключ и ссылка."""
    try:
        import segno
    except ImportError:
        return None
    qr = segno.make(text, error="m", micro=False)
    return ["".join("1" if v else "0" for v in row) for row in qr.matrix_iter(scale=1, border=0)]


def totp_setup_info(name: str, secret: str) -> dict:
    uri = core.totp_uri(secret, name, HOST)
    return {"secret": secret, "uri": uri, "qr": qr_rows(uri), "account": name, "issuer": HOST}


@app.post("/api/logout")
def logout():
    sess = current_session()
    if sess is not None:
        core.end_session(db(), sess["id"])
    session.clear()
    return jsonify(ok=True)


# ---------------------------------------------------------------- сеансы --

def session_json(row) -> dict:
    return {"id": row["pid"], "created": row["created"], "seen": row["seen"], "ip": row["ip"],
            "agent": row["agent"], "current": row["id"] == g.sess["id"]}


@app.get("/api/sessions")
@need()
def api_sessions():
    rows = [r for r in core.list_sessions(db(), g.user["id"])
            if time.time() - r["seen"] <= SESSION_IDLE]
    return jsonify(sessions=[session_json(r) for r in rows])


@app.delete("/api/sessions/<pid>")
@need()
def api_session_end(pid):
    row = next((r for r in core.list_sessions(db(), g.user["id"]) if r["pid"] == pid), None)
    if row is None:
        raise HttpError(404, "Session not found")
    core.end_session(db(), row["id"])
    log.info("session end user=%s ip=%s (%s)", g.user["name"], row["ip"], "current" if row["id"] == g.sess["id"] else "other")
    if row["id"] == g.sess["id"]:
        session.clear()
    return jsonify(ok=True)


@app.post("/api/sessions/end-others")
@need()
def api_sessions_end_others():
    n = core.end_sessions(db(), g.user["id"], keep=g.sess["id"])
    log.info("sessions end-others user=%s count=%d", g.user["name"], n)
    return jsonify(ok=True, ended=n)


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
            raise HttpError(429, "Too many attempts, try again later", retry_after=wait)
        with hash_slot():
            if not core.verify_password(str(payload.get("current", "")), me_["pw"]):
                raise HttpError(403, "The current password is wrong")
        limiter.success(ip)
    try:
        # остальные сеансы пользователя завершаются; свой текущий — нет
        core.update_user(db(), target, password=str(payload.get("new", "")),
                         keep_session=g.sess["id"] if target == me_["name"] else None)
    except ValueError as e:
        raise HttpError(400, e.args[0] if e.args else str(e))
    log.info("passwd by=%s user=%s", me_["name"], target)
    return jsonify(ok=True)


# ------------------------------------------------- вход по коду из приложения --

def check_own_password(password) -> None:
    """Подтверждение паролем для важных изменений (украденной cookie для них мало)."""
    ip = client_ip()
    wait = limiter.begin(ip)
    if wait:
        raise HttpError(429, "Too many attempts, try again later", retry_after=wait)
    with hash_slot():
        if not core.verify_password(str(password or ""), g.user["pw"]):
            raise HttpError(403, "Wrong password")
    limiter.success(ip)


def two_fa_json(user) -> dict:
    return {"on": core.totp_on(user), "required": "a" in user["perms"], "codes_left": core.recovery_left(user)}


@app.get("/api/2fa")
@need()
def api_2fa():
    return jsonify(two_fa_json(g.user))


@app.post("/api/2fa/setup")
@need()
def api_2fa_setup():
    """Новый ключ: включить вход по коду или перенести его на новый телефон (старый ключ
    действует, пока новый не подтверждён кодом). Нужен пароль: иначе чужая cookie позволила бы
    включить код на чужом телефоне и запереть хозяина аккаунта."""
    check_own_password(json_body().get("password"))
    secret = core.totp_new_secret()
    session["setup2fa"] = pending.add(uid=g.user["id"], sess=g.sess["id"], secret=secret)
    return jsonify(totp_setup_info(g.user["name"], secret))


@app.post("/api/2fa/enable")
@need()
def api_2fa_enable():
    token = session.get("setup2fa")
    item = pending.get(token)
    if item is None or item["uid"] != g.user["id"] or item["sess"] != g.sess["id"]:
        raise HttpError(400, "The setup took too long. Start again.", code="expired")
    counter = core.totp_match(item["secret"], str(json_body().get("code", ""))[:64])
    if counter is None:
        if not pending.failed(token):
            session.pop("setup2fa", None)
            raise HttpError(400, "The setup took too long. Start again.", code="expired")
        raise HttpError(400, "Wrong code. Check that the time on your phone is set automatically.")
    if not pending.drop(token):
        raise HttpError(400, "The setup took too long. Start again.", code="expired")
    session.pop("setup2fa", None)
    codes = core.totp_enable(db(), g.user["id"], item["secret"], counter)
    log.info("2fa enabled user=%s ip=%s", g.user["name"], client_ip())
    return jsonify(ok=True, codes=codes)


@app.post("/api/2fa/codes")
@need()
def api_2fa_codes():
    if not core.totp_on(g.user):
        raise HttpError(400, "Two-factor authentication is off")
    check_own_password(json_body().get("password"))
    codes = core.totp_new_codes(db(), g.user["id"])
    log.info("2fa new recovery codes user=%s ip=%s", g.user["name"], client_ip())
    return jsonify(codes=codes)


@app.post("/api/2fa/disable")
@need()
def api_2fa_disable():
    if "a" in g.user["perms"]:
        raise HttpError(403, "Administrators always sign in with a code from the app")
    check_own_password(json_body().get("password"))
    core.totp_disable(db(), g.user["id"])
    log.info("2fa disabled user=%s ip=%s", g.user["name"], client_ip())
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
    return jsonify(kind="file", path=norm(rel), entry=entry_info(name, target.stat(), target))


@app.get("/api/stat")
@need("rw")
def api_stat():
    rel = request.args.get("path", "")
    target = resolve(rel)
    name = norm(rel).rsplit("/", 1)[-1] or (g.user["home"].rsplit("/", 1)[-1] if g.user["home"] else HOST)
    return jsonify(entry_info(name, target.stat(), target))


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
        raise HttpError(400, "This is a folder")
    size = vaultcrypt.plain_size(target)
    if size > CAT_MAX_BYTES:
        raise HttpError(400, M("The file is too large to preview ({0}) — download it", Size(size)))
    data = vaultcrypt.read_all(target, CAT_MAX_BYTES)
    if b"\x00" in data[:8192]:
        raise HttpError(400, "This is not a text file — download it")
    return jsonify(text=data.decode("utf-8", errors="replace"))


@app.get("/api/walk")
@need("rw")
def api_walk():
    """find (q=шаблон имени) и tree (depth=глубина)."""
    root = get_root()
    base = resolve(request.args.get("path", ""))
    if not base.is_dir():
        raise HttpError(400, "Not a folder")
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
        return err("Your account is not allowed to download files", 403)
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


def send_plain(target: Path, name: str, mimetype: str | None = None, inline: bool = False) -> Response:
    """Отдать файл хранилища (зашифрованный — расшифровывая на лету). Поддерживает Range
    (докачка, перемотка видео, многопоточные загрузчики), If-Range, ETag и Last-Modified."""
    st = target.stat()
    size = vaultcrypt.plain_size(target, st)
    etag = f"{st.st_mtime_ns:x}-{size:x}"   # не от inode: после шифрования «на месте» содержимое то же
    modified = datetime.fromtimestamp(int(st.st_mtime), tz=timezone.utc)
    rv = Response(mimetype=mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream",
                  direct_passthrough=True)
    rv.set_etag(etag)
    rv.last_modified = modified
    rv.accept_ranges = "bytes"
    rv.cache_control.no_cache = True
    disposition = content_disposition(name)
    rv.headers["Content-Disposition"] = disposition.replace("attachment", "inline", 1) if inline else disposition
    if not is_resource_modified(request.environ, etag=etag, last_modified=modified):
        rv.status_code = 304
        return rv
    start, end = 0, size
    rng = request.range
    if rng is not None:
        ir = request.if_range
        fresh = (ir.etag is None and ir.date is None) or ir.etag == etag or (
            ir.date is not None and ir.etag is None and int(st.st_mtime) <= ir.date.timestamp())
        if fresh and len(rng.ranges) == 1:
            r = rng.range_for_length(size)
            if r is None:
                rv.status_code = 416
                rv.headers["Content-Range"] = f"bytes */{size}"
                return rv
            start, end = r
            rv.status_code = 206
            rv.content_range = ContentRange("bytes", start, end, size)
    rv.content_length = end - start
    rv.response = vaultcrypt.iter_range(target, start, end)
    return rv


def file_response(target: Path, name: str):
    return send_plain(target, name, "application/octet-stream")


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
    resp = send_plain(target, name, mt, inline=True)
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
        return err("Your account is not allowed to download files", 403)
    paths = request.args.getlist("p")
    if not paths or len(paths) > 1000:
        raise HttpError(400, "Nothing selected")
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
                        zi.file_size = vaultcrypt.plain_size(path)
                        with vaultcrypt.open_file(path) as src, zf.open(zi, "w") as dst:
                            while chunk := src.read(1024 * 1024):
                                dst.write(chunk)
                                if len(sink.buf) >= 256 * 1024:
                                    yield sink.take()
                except (OSError, CryptoError) as e:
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


def new_part(uid: str):
    """Файл недокачанной загрузки. Если шифрование включено, он сразу пишется зашифрованным:
    открытый текст не попадает на диск даже временно."""
    STAGING.mkdir(exist_ok=True)
    part = STAGING / f"{uid}.part"
    return part, vaultcrypt.new_writer(part)


def get_upload(uid: str) -> dict:
    it = uploads.items.get(uid)
    if it is None or it["uid"] != g.user["id"]:
        raise HttpError(404, "Upload not found (it may have expired)")
    return it


@app.post("/api/upload")
@need("w")
def upload_start():
    if not WRITABLE:
        raise HttpError(503, "The storage is read-only")
    p = json_body()
    try:
        size = int(p.get("size"))
    except (TypeError, ValueError):
        raise HttpError(400, "Invalid file size")
    if size < 0:
        raise HttpError(400, "Invalid file size")
    if MAX_UPLOAD and size > MAX_UPLOAD:
        raise HttpError(413, M("The file is too large (limit {0})", Size(MAX_UPLOAD)))
    parts = [x for x in str(p.get("name", "")).split("/") if x not in ("", ".")]
    if not parts or len(parts) > 32:
        raise HttpError(400, "Invalid file name")
    for x in parts:
        clean_name(x)
    dest_dir = resolve(str(p.get("dir", "")))
    if not dest_dir.is_dir():
        raise HttpError(400, "Not a folder")
    uploads.cleanup()
    free = shutil.disk_usage(FILES_DIR).free
    if size > free - uploads.reserved() - MIN_FREE:
        raise HttpError(507, M("Not enough free space on the server ({0} available)", Size(max(0, free - MIN_FREE))))
    mtime = p.get("mtime")
    mtime = int(mtime) if isinstance(mtime, (int, float)) and 0 < mtime < 2**33 else None
    uid = secrets.token_urlsafe(18)
    part, writer = new_part(uid)
    with uploads.lock:
        uploads.items[uid] = {
            "id": uid, "uid": g.user["id"], "dir": dest_dir, "parts": parts, "size": size, "offset": 0,
            "mtime": mtime, "overwrite": bool(p.get("overwrite")) and has(g.user, "d"),
            "part": part, "w": writer, "t": time.time(), "lock": threading.Lock(),
        }
    return jsonify(id=uid, offset=0, chunk=CHUNK_MAX)


@app.put("/api/upload/<uid>")
@need("w")
def upload_chunk(uid):
    return jsonify(offset=write_chunk(get_upload(uid)))


def write_chunk(it: dict) -> int:
    """Записывает кусок из тела запроса в .part-файл загрузки. Возвращает новый offset."""
    try:
        offset = int(request.args.get("offset", "-1"))
    except ValueError:
        offset = -1
    length = request.content_length
    if length is None:
        raise HttpError(411, "Content-Length header required")
    if length > CHUNK_MAX:
        raise HttpError(413, "File chunk is too large")
    with it["lock"]:
        w = it["w"]
        current = w.size
        if offset < 0 or offset > current:
            raise HttpError(409, "Offset mismatch", offset=current)
        if offset + length > it["size"]:
            raise HttpError(400, "The chunk goes past the file size")
        request.max_content_length = CHUNK_MAX
        stream = request.stream
        written = 0
        w.rewind(offset)  # повтор куска: отбрасываем то, что могло дописаться в прошлый раз
        while written < length:
            buf = stream.read(min(1024 * 1024, length - written))
            if not buf:
                break
            w.write(buf)
            written += len(buf)
        it["offset"] = offset + written
        it["t"] = time.time()
    if written != length:
        raise HttpError(400, "The chunk was not received completely", offset=it["offset"])
    return it["offset"]


@app.post("/api/upload/<uid>/done")
@need("w")
def upload_done(uid):
    it = get_upload(uid)
    dest, renamed, overwritten = place_upload(it, get_root())
    log.info("upload user=%s file=%s size=%d%s", g.user["name"], rel_of(dest), it["size"],
             " (overwrite)" if overwritten else "")
    return jsonify(name=dest.name, path=rel_of(dest), renamed=renamed, overwritten=overwritten)


def place_upload(it: dict, limit: Path):
    """Докачанный файл — на своё место. Возвращает (путь, переименован, перезаписан)."""
    with it["lock"]:
        have = it["w"].size
        if have != it["size"]:
            raise HttpError(409, "The file was not uploaded completely", offset=have)
        if not it["dir"].is_dir():
            raise HttpError(409, "The destination folder was deleted")
        it["w"].finish()
        renamed = overwritten = False
        with uploads.move_lock:
            parent = make_dirs(it["dir"], it["parts"][:-1], limit)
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
        uploads.items.pop(it["id"], None)
    return dest, renamed, overwritten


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
        raise HttpError(400, "No name given")
    if p.get("parents"):
        made = make_dirs(get_root(), raw, get_root())
    else:
        made = resolve_new(rel)
        if os.path.lexists(made):
            raise HttpError(409, "This name is already taken")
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
        raise HttpError(409, "This is a folder — it can only be deleted together with its contents")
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
        raise HttpError(409, M("The name “{0}” is already taken", dest.name))
    if src.is_dir() and not src.is_symlink() and inside(dest.parent.resolve(), src.resolve()):
        raise HttpError(400, "A folder cannot be moved into itself")
    old_store = storage_rel(src)
    move_into_place(src, dest)
    core.share_paths_moved(db(), old_store, storage_rel(dest))
    log.info("mv user=%s %s -> %s", g.user["name"], rel_of(src), rel_of(dest))
    return jsonify(ok=True, path=rel_of(dest))


# ------------------------------------------------------- пользователи --

def user_json(u) -> dict:
    return {"name": u["name"], "perms": core.fmt_perms(u["perms"]), "home": u["home"],
            "created": u["created"], "last_login": u["last_login"], "last_ip": u["last_ip"],
            "telegram": ("@" + u["tg_name"] if u["tg_name"] else "linked") if u["tg_id"] else None,
            "totp": core.totp_on(u)}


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
        raise HttpError(400, e.args[0] if e.args else str(e))
    ensure_home(user["home"])
    log.info("useradd by=%s user=%s perms=%s home=/%s", g.user["name"], user["name"], user["perms"], user["home"])
    return jsonify(user=user_json(user))


@app.patch("/api/users/<name>")
@need("a")
def api_usermod(name):
    p = json_body()
    fields = {k: str(p[k]) for k in ("perms", "home", "password") if k in p}
    if not fields:
        raise HttpError(400, "Nothing to change")
    try:
        user = core.update_user(db(), name, **fields, keep_session=g.sess["id"])
    except ValueError as e:
        raise HttpError(400, e.args[0] if e.args else str(e))
    ensure_home(user["home"])
    log.info("usermod by=%s user=%s fields=%s", g.user["name"], user["name"], ",".join(fields))
    return jsonify(user=user_json(user))


@app.delete("/api/users/<name>/2fa")
@need("a")
def api_user_2fa_off(name):
    """Телефон потерян: администратор отключает пользователю вход по коду (свой — нельзя)."""
    user = core.get_user(db(), name.strip().lower())
    if user is None:
        raise HttpError(404, M("No such user: “{0}”", name))
    if user["id"] == g.user["id"]:
        raise HttpError(400, "You cannot reset your own two-factor authentication")
    core.totp_disable(db(), user["id"])
    log.info("2fa reset by=%s user=%s", g.user["name"], user["name"])
    return jsonify(user=user_json(core.get_user_by_id(db(), user["id"])))


@app.delete("/api/users/<name>")
@need("a")
def api_userdel(name):
    if name.strip().lower() == g.user["name"]:
        raise HttpError(400, "You cannot delete yourself")
    try:
        core.delete_user(db(), name)
    except ValueError as e:
        raise HttpError(400, e.args[0] if e.args else str(e))
    log.info("userdel by=%s user=%s", g.user["name"], name)
    return jsonify(ok=True)


# ------------------------------------------------------- публичные ссылки --
# /s/<token> — скачивание без входа. Ссылка работает, пока:
#   не истёк срок, не исчерпан лимит скачиваний, а у автора ещё есть права r и s.

BOT_UA = re.compile(r"bot|crawl|spider|preview|facebookexternalhit|whatsapp|telegram|slack|discord|"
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
        raise HttpError(400, "Invalid expiry")
    if max_dl is not None and not (isinstance(max_dl, int) and 1 <= max_dl <= 1_000_000):
        raise HttpError(400, "Invalid download limit")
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
        raise HttpError(404, "Link not found")
    core.delete_share(db(), token)
    log.info("share revoke user=%s path=/%s", g.user["name"], share["path"])
    return jsonify(ok=True)


def share_page(status: int, title: str, body: str, meta: str = "") -> Response:
    page = (
        f'<!doctype html><html lang="{req_lang()}"><head><meta charset="utf-8">'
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
    lang = req_lang()
    return share_page(status, tr("Link is no longer valid", lang), (
        f'<p class="cmd"><span class="p">$</span> wget {url}</p>'
        f'<p class="err">{html.escape(tr("ERROR: this link has expired or was disabled.", lang))}</p>'
        f'<p class="dim">{html.escape(tr("Ask the person who sent it to share the file again.", lang))}</p>'))


def busy_page() -> Response:
    """Слишком много скачиваний одновременно с этого адреса (или всего на сервере)."""
    lang = req_lang()
    resp = share_page(429, tr("Too many downloads at once", lang), (
        f'<p class="cmd"><span class="p">$</span> wget {html.escape(request.url)}</p>'
        f'<p class="err">{html.escape(tr("ERROR: too many downloads are running at the same time.", lang))}</p>'
        f'<p class="dim">{html.escape(tr("Wait until the other downloads finish and try again.", lang))}</p>'))
    resp.headers["Retry-After"] = "30"
    return resp


def resolve_storage(path: str, root: Path) -> Path:
    try:
        real = FILES_DIR.joinpath(*split_rel(path)).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise not_found()
    if not inside(real, root) or inside(real, STAGING):
        raise not_found()
    return real


@app.route("/s/<token>", methods=["GET", "HEAD"])
@limit_concurrency(public_downloads, busy_page)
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
        lang = req_lang()
        desc = (tr("folder · downloads as a .zip", lang) if is_dir
                else tr(M("{0} · file", Size(vaultcrypt.plain_size(target))), lang))
        meta = (f'<meta property="og:title" content="{html.escape(name)}">'
                f'<meta property="og:description" content="{html.escape(desc)}">'
                f'<meta property="og:site_name" content="{html.escape(HOST)}">')
        return share_page(200, name, f'<p class="cmd"><span class="p">$</span> wget {html.escape(request.url)}</p>'
                                     f'<p><b>{html.escape(name)}</b> <span class="dim">· {html.escape(desc)}</span></p>', meta)

    limit, used, last = share["max_downloads"], share["downloads"], share["last_download"]
    available = limit is None or used < limit
    # Докачка (Range не с нуля) не считается новым скачиванием — но только в течение RESUME_WINDOW
    # после начала скачивания и с того же адреса. Иначе по ссылке с лимитом можно было бы
    # качать сколько угодно, просто начиная с первого байта.
    continuing = (range_continues() and bool(last) and now - last < RESUME_WINDOW
                  and (limit is None or used <= limit) and same_net(share["last_ip"], ip))
    if request.method == "GET" and not continuing:
        cur = db().execute(
            "UPDATE shares SET downloads = downloads + 1, last_download = ?, last_ip = ? "
            "WHERE token = ? AND (max_downloads IS NULL OR downloads < max_downloads)", (now, ip, token))
        if cur.rowcount == 0:
            return gone_page()
        log.info("share download link=%s… path=/%s by=%s ip=%s", token[:6], share["path"], owner["name"], ip)
    elif not (available or continuing):
        return gone_page()

    if is_dir:
        return zip_response(zip_entries(target, name, root), f"{name}.zip")
    return file_response(target, name)


# ------------------------------------------------------------- передачи --
# Администратор создаёт ссылку /u/<token>. Человек без аккаунта отправляет по ней файлы (один раз,
# в пределах лимита) и получает ссылку на скачивание /t/<dl_token>, которую можно переслать кому угодно.
# Через заданное число дней ссылка перестаёт работать, а файлы удаляются сами.

TRANSFER_SIZES_GB = (1, 5, 20)
TRANSFER_MAX_FILES = 1000
TRANSFER_STALE = 3600          # отправитель пропал больше часа назад — ссылку можно начать заново
transfer_lock = threading.Lock()


def transfer_json(t) -> dict:
    keys = t.keys()
    folder = None
    if t["path"] is not None:
        try:
            folder = rel_to_root(FILES_DIR.joinpath(*split_rel(t["path"])), get_root())
        except HttpError:
            folder = None
    return {
        "id": t["id"], "token": t["token"], "dl_token": t["dl_token"], "label": t["label"],
        "max_bytes": t["max_bytes"], "days": t["days"], "created": t["created"], "expires": t["expires"],
        "state": t["state"], "files": t["files"], "bytes": t["bytes"], "done_at": t["done_at"],
        "delete_at": t["delete_at"], "downloads": t["downloads"], "folder": folder,
        "owner": t["owner"] if "owner" in keys else None,
    }


def rel_to_root(path: Path, root: Path):
    """Путь относительно корня пользователя или None, если он вне его папки."""
    return str(path.relative_to(root)) if inside(path, root) else None


def guest_file_name(name: str) -> str:
    """Имя файла от гостя: без пути, невидимых символов и точки в начале (иначе файл станет скрытым)."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join("_" if storage.bad_chars(c) else c for c in name).strip()
    if name.startswith("."):
        name = "_" + name
    while len(name.encode()) > 200:
        name = name[:-1]
    return clean_name(name or "file")


def transfer_dir(t):
    """Папка с файлами передачи или None, если её уже нет."""
    if not t["path"]:
        return None
    try:
        p = FILES_DIR.joinpath(*split_rel(t["path"]))
    except HttpError:
        return None
    if p == FILES_DIR or p.is_symlink() or not p.is_dir() or not inside(p.resolve(), FILES_DIR):
        return None
    return p


def cancel_transfer_uploads(tid: int) -> None:
    with uploads.lock:
        items = [uploads.items.pop(k) for k, it in list(uploads.items.items()) if it.get("tid") == tid]
    for it in items:
        it["part"].unlink(missing_ok=True)


def remove_transfer(con, t) -> None:
    """Удалить передачу целиком: незаконченные загрузки, папку с файлами и запись."""
    cancel_transfer_uploads(t["id"])
    folder = transfer_dir(t)
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)
        core.share_paths_removed(con, t["path"])
    core.delete_transfer(con, t["id"])


@app.get("/api/transfers")
@need("a")
def api_transfer_list():
    return jsonify(transfers=[transfer_json(t) for t in core.list_transfers(db())])


@app.post("/api/transfers")
@need("a")
def api_transfer_create():
    p = json_body()
    max_gb, days = p.get("max_gb"), p.get("days")
    if max_gb is not None and max_gb not in TRANSFER_SIZES_GB:
        raise HttpError(400, "Invalid size limit")
    if days not in core.TRANSFER_DAYS:
        raise HttpError(400, "Invalid expiry")
    base = "Передачи" if req_lang() == "ru" else "Transfers"
    t = core.create_transfer(db(), g.user["id"], clean_label(p.get("label")),
                             max_gb * 1024**3 if max_gb else None, days, base)
    log.info("transfer create by=%s id=%s limit=%s days=%s", g.user["name"], t["id"], max_gb, days)
    return jsonify(transfer=transfer_json(t))


@app.delete("/api/transfers/<int:tid>")
@need("a")
def api_transfer_delete(tid):
    t = core.get_transfer_by_id(db(), tid)
    if t is None:
        raise HttpError(404, "Transfer not found")
    with transfer_lock:
        remove_transfer(db(), t)
    log.info("transfer delete by=%s id=%s", g.user["name"], tid)
    return jsonify(ok=True)


# --- страница отправки (без входа) ---

def guest_transfer(token: str):
    """Передача по токену из ссылки. Неизвестный токен засчитывается как попытка перебора."""
    ip = client_ip()
    if bad_links.blocked(ip):
        raise HttpError(429, "Too many attempts, try again later")
    t = core.get_transfer(db(), token) if re.fullmatch(r"[\w-]{8,64}", token) else None
    if t is None:
        bad_links.begin(ip)
        raise HttpError(404, "Link is no longer valid")
    return t


def is_sender(t) -> bool:
    secret = request.headers.get("X-Sender", "")
    if not t["sender"] or not 16 <= len(secret) <= 128:
        return False
    return hmac.compare_digest(t["sender"], hashlib.sha256(secret.encode()).hexdigest())


def need_sender(t) -> None:
    if t["state"] != "sending" or not is_sender(t):
        drain_body()
        raise HttpError(409, "The transfer was started in another window")


def transfer_url(kind: str, token: str) -> str:
    return f"{request.host_url.rstrip('/')}/{kind}/{token}"


@app.get("/u/<token>")
def transfer_page(token):
    try:
        t = guest_transfer(token)
    except HttpError as e:
        return gone_page(429 if e.status == 429 else 404)
    if t["state"] != "done" and t["expires"] < time.time():
        return gone_page()
    return send_from_directory(app.static_folder, "send.html", max_age=0)


@app.get("/api/u/<token>")
def api_transfer_info(token):
    t = guest_transfer(token)
    now = time.time()
    mine = is_sender(t)
    data = {"label": t["label"], "host": HOST, "max_bytes": t["max_bytes"], "days": t["days"],
            "expires": t["expires"], "chunk": CHUNK_MAX, "max_files": TRANSFER_MAX_FILES, "state": t["state"]}
    if t["state"] == "done":
        if not mine or not t["dl_token"]:
            raise HttpError(410, "Files have already been sent with this link")
        data.update(url=transfer_url("t", t["dl_token"]), files=t["files"], bytes=t["bytes"], delete_at=t["delete_at"])
    elif t["expires"] < now:
        raise HttpError(410, "Link is no longer valid")
    elif t["state"] == "sending" and not mine and now - (t["active"] or 0) < TRANSFER_STALE:
        data["state"] = "busy"
    return jsonify(data)


@app.post("/api/u/<token>/start")
def api_transfer_start(token):
    request.max_content_length = 1024 * 1024   # список до 1000 файлов с длинными именами
    t = guest_transfer(token)
    secret = request.headers.get("X-Sender", "")
    if not 16 <= len(secret) <= 128:
        raise HttpError(400, "Bad request")
    if not WRITABLE:
        raise HttpError(503, "The storage is read-only")
    p = json_body()
    files = p.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= TRANSFER_MAX_FILES:
        raise HttpError(400, M("Choose from 1 to {0} files", TRANSFER_MAX_FILES))
    names, total = [], 0
    for f in files:
        if not isinstance(f, dict):
            raise HttpError(400, "Bad request")
        name, size = str(f.get("name", "")), f.get("size")
        if not isinstance(size, int) or size < 0:
            raise HttpError(400, "Invalid file size")
        names.append((guest_file_name(name), size, f.get("mtime")))
        total += size
    if t["max_bytes"] and total > t["max_bytes"]:
        raise HttpError(413, M("Too much: {0} selected, the limit is {1}", Size(total), Size(t["max_bytes"])))
    if MAX_UPLOAD and any(size > MAX_UPLOAD for _n, size, _m in names):
        raise HttpError(413, M("The file is too large (limit {0})", Size(MAX_UPLOAD)))
    with transfer_lock:
        t = core.get_transfer(db(), token)
        now = int(time.time())
        if t is None or t["state"] == "done" or t["expires"] < now:
            raise HttpError(410, "Link is no longer valid")
        if t["state"] == "sending":
            if not is_sender(t) and now - (t["active"] or 0) < TRANSFER_STALE:
                raise HttpError(409, "Files are already being sent with this link from another window")
            # тот же браузер начал заново (или прежний отправитель пропал) — убираем недокачанное
            cancel_transfer_uploads(t["id"])
            old = transfer_dir(t)
            if old is not None:
                shutil.rmtree(old, ignore_errors=True)
        owner = core.get_user_by_id(db(), t["uid"])
        if owner is None or not has(owner, "a"):
            raise HttpError(410, "Link is no longer valid")
        uploads.cleanup()
        free = shutil.disk_usage(FILES_DIR).free
        if total > free - uploads.reserved() - MIN_FREE:
            raise HttpError(507, M("Not enough free space on the server ({0} available)", Size(max(0, free - MIN_FREE))))
        root = user_root(owner)
        base = make_dirs(root, [t["base"]], root)
        title = " ".join(x for x in (time.strftime("%Y-%m-%d"), t["label"].replace("/", "-").lstrip(".")) if x)
        folder = free_name(base, clean_name(title))
        folder.mkdir(mode=0o755)
        items = []
        for name, size, mtime in names:
            uid = secrets.token_urlsafe(18)
            part, writer = new_part(uid)
            items.append({
                "id": uid, "uid": None, "tid": t["id"], "dir": folder, "parts": [name], "size": size, "offset": 0,
                "mtime": int(mtime) if isinstance(mtime, (int, float)) and 0 < mtime < 2**33 else None,
                "overwrite": False, "part": part, "w": writer, "t": time.time(), "lock": threading.Lock(),
            })
        with uploads.lock:
            for it in items:
                uploads.items[it["id"]] = it
        db().execute("UPDATE transfers SET state = 'sending', sender = ?, active = ?, path = ?, files = 0, bytes = 0 "
                     "WHERE id = ?", (hashlib.sha256(secret.encode()).hexdigest(), now, storage_rel(folder), t["id"]))
    log.info("transfer start id=%s ip=%s files=%d size=%d", t["id"], client_ip(), len(names), total)
    return jsonify(uploads=[{"id": it["id"], "name": it["parts"][0]} for it in items], chunk=CHUNK_MAX)


def transfer_upload(t, uid: str) -> dict:
    it = uploads.items.get(uid)
    if it is None or it.get("tid") != t["id"]:
        drain_body()
        raise HttpError(404, "Upload not found (it may have expired)")
    return it


def guest_busy():
    return err("Too many uploads at once from your address", 429, retry_after=5)


@app.put("/api/u/<token>/up/<uid>")
@limit_concurrency(guest_uploads, guest_busy)
def api_transfer_chunk(token, uid):
    t = guest_transfer(token)
    need_sender(t)
    offset = write_chunk(transfer_upload(t, uid))
    db().execute("UPDATE transfers SET active = ? WHERE id = ?", (int(time.time()), t["id"]))
    return jsonify(offset=offset)


@app.post("/api/u/<token>/up/<uid>/done")
def api_transfer_file_done(token, uid):
    t = guest_transfer(token)
    need_sender(t)
    it = transfer_upload(t, uid)
    dest, renamed, _ = place_upload(it, FILES_DIR)
    db().execute("UPDATE transfers SET active = ?, files = files + 1, bytes = bytes + ? WHERE id = ?",
                 (int(time.time()), it["size"], t["id"]))
    return jsonify(name=dest.name, renamed=renamed)


@app.post("/api/u/<token>/finish")
def api_transfer_finish(token):
    t = guest_transfer(token)
    need_sender(t)
    with transfer_lock:
        t = core.get_transfer_by_id(db(), t["id"])
        if t is None or t["state"] != "sending":
            raise HttpError(409, "The transfer was started in another window")
        if any(it.get("tid") == t["id"] for it in list(uploads.items.values())):
            raise HttpError(409, "Not all files have been uploaded yet")
        folder = transfer_dir(t)
        if folder is None or t["files"] == 0:
            raise HttpError(400, "No files were sent")
        now = int(time.time())
        dl = secrets.token_urlsafe(12)
        db().execute("UPDATE transfers SET state = 'done', dl_token = ?, done_at = ?, delete_at = ?, notified = 0 "
                     "WHERE id = ?", (dl, now, now + t["days"] * 86400, t["id"]))
    log.info("transfer done id=%s ip=%s files=%d size=%d", t["id"], client_ip(), t["files"], t["bytes"])
    return jsonify(url=transfer_url("t", dl), delete_at=now + t["days"] * 86400)


# --- ссылка на скачивание (без входа) ---

def transfer_by_dl(dl_token: str):
    """Готовая передача по ссылке на скачивание и её папка, иначе None."""
    ip = client_ip()
    if bad_links.blocked(ip):
        return None, None
    t = core.get_transfer_by_dl(db(), dl_token) if re.fullmatch(r"[\w-]{8,64}", dl_token) else None
    if t is None:
        bad_links.begin(ip)
        return None, None
    if t["state"] != "done" or (t["delete_at"] or 0) < time.time():
        return None, None
    folder = transfer_dir(t)
    return (t, folder) if folder is not None else (None, None)


def transfer_title(t, lang: str) -> str:
    return t["label"] or tr("Files", lang)


@app.get("/t/<dl_token>")
def transfer_download_page(dl_token):
    t, folder = transfer_by_dl(dl_token)
    if t is None:
        return gone_page(404)
    lang = req_lang()
    items = [(info, path) for info, path, link in scan_dir(folder, folder) if not link]
    files = [(info, path) for info, path in items if info["type"] == "file"]
    total = sum(info["size"] for info, _p in files)
    title = transfer_title(t, lang)
    until = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(t["delete_at"]))
    summary = tr(M("{0} · {1} · available until {2}", tr(M("files: {0}", len(files)), lang), Size(total), until), lang)
    if BOT_UA.search(request.headers.get("User-Agent", "")):
        meta = (f'<meta property="og:title" content="{html.escape(title)}">'
                f'<meta property="og:description" content="{html.escape(summary)}">'
                f'<meta property="og:site_name" content="{html.escape(HOST)}">')
        return share_page(200, title, f"<p><b>{html.escape(title)}</b></p><p class=\"dim\">{html.escape(summary)}</p>", meta)
    rows = []
    for info, _p in items:
        is_dir = info["type"] == "dir"
        size = tr(M("folder · in the .zip"), lang) if is_dir else tr(Size(info["size"]), lang)
        link = "" if is_dir else (f'<a class="dl" href="/t/{dl_token}/f/{quote(info["name"])}">'
                                  f'{html.escape(tr("Download", lang))}</a>')
        rows.append(f'<li><span class="nm">{html.escape(info["name"])}</span>'
                    f'<span class="sz dim">{html.escape(size)}</span>{link}</li>')
    body = (f'<p class="cmd"><span class="p">$</span> ls ~/{html.escape(HOST)}/transfer</p>'
            f'<h1>{html.escape(title)}</h1><p class="dim">{html.escape(summary)}</p>'
            f'<ul class="files">{"".join(rows)}</ul>'
            f'<p><a class="btn" href="/t/{dl_token}/zip">{html.escape(tr("Download all (.zip)", lang))}</a></p>')
    return share_page(200, title, body)


def count_transfer_download(t) -> None:
    if request.method == "GET" and not range_continues():
        db().execute("UPDATE transfers SET downloads = downloads + 1 WHERE id = ?", (t["id"],))


@app.get("/t/<dl_token>/f/<path:name>")
@limit_concurrency(public_downloads, busy_page)
def transfer_download_file(dl_token, name):
    t, folder = transfer_by_dl(dl_token)
    if t is None:
        return gone_page(404)
    target = storage.resolve(folder, name)
    if not target.is_file():
        return gone_page(404)
    count_transfer_download(t)
    if not range_continues():
        log.info("transfer download id=%s file=%s ip=%s", t["id"], target.name, client_ip())
    return file_response(target, target.name)


@app.get("/t/<dl_token>/zip")
@limit_concurrency(public_downloads, busy_page)
def transfer_download_zip(dl_token):
    t, folder = transfer_by_dl(dl_token)
    if t is None:
        return gone_page(404)
    count_transfer_download(t)
    name = transfer_title(t, req_lang())
    log.info("transfer download id=%s zip ip=%s", t["id"], client_ip())
    return zip_response(zip_entries(folder, name, folder), f"{name}.zip")


# --- уборка: истёкшие передачи удаляются вместе с файлами ---

def cleanup_transfers() -> None:
    now = int(time.time())
    with closing(core.open_db(DB_PATH)) as con, transfer_lock:
        for t in con.execute("SELECT * FROM transfers").fetchall():
            expired = (
                (t["state"] == "done" and (t["delete_at"] or 0) <= now)
                or (t["state"] == "open" and t["expires"] <= now)
                or (t["state"] == "sending" and t["expires"] <= now and (t["active"] or 0) < now - 86400)
            )
            if expired:
                remove_transfer(con, t)
                log.info("transfer expired id=%s state=%s", t["id"], t["state"])


def _janitor() -> None:
    while True:
        try:
            cleanup_transfers()
        except Exception:  # noqa: BLE001 — уборка не должна останавливаться
            log.exception("transfers cleanup failed")
        time.sleep(600)


if WRITABLE:
    threading.Thread(target=_janitor, name="transfers-cleanup", daemon=True).start()


# ------------------------------------------------------------ шифрование --
# Файлы на диске зашифрованы (vaultcrypt.py). Администратор видит состояние и может скачать
# резервную копию ключа: без неё при потере папки data/ файлы не восстановить.

META_KEY_SAVED = "enc_key_saved"


def encryption_brief() -> dict:
    state = vaultcrypt.STATE["state"]
    return {"state": state,
            "backup_needed": state == "ok" and not core.meta_get(db(), META_KEY_SAVED)}


@app.get("/api/encryption")
@need("a")
def api_encryption():
    sw = vaultcrypt.SWEEP
    data = encryption_brief()
    data.update(
        key_id=vaultcrypt.STATE.get("key_id"), encrypt_new=vaultcrypt.encrypt_new(),
        key_saved=core.meta_get(db(), META_KEY_SAVED), algorithm="AES-256-GCM",
        sweep={k: sw[k] for k in ("running", "last", "took", "encrypted", "encrypted_bytes",
                                  "plain", "plain_bytes", "converted")},
        errors=[{"path": storage.rel_to(Path(path), FILES_DIR), "error": e} for path, e in sw["errors"][:20]],
        error_count=len(sw["errors"]),
    )
    return jsonify(data)


@app.post("/api/encryption/key")
@need("a")
def api_encryption_key():
    """Резервная копия ключа — только после повторного ввода пароля."""
    ip = client_ip()
    wait = limiter.begin(ip)
    if wait:
        raise HttpError(429, "Too many attempts, try again later", retry_after=wait)
    with hash_slot():
        if not core.verify_password(str(json_body().get("password", "")), g.user["pw"]):
            raise HttpError(403, "The current password is wrong")
    limiter.success(ip)
    try:
        key = vaultcrypt.master_key()
    except CryptoError:
        raise HttpError(409, "The encryption key is not loaded") from None
    core.meta_set(db(), META_KEY_SAVED, int(time.time()))
    log.warning("encryption key backup downloaded by=%s ip=%s", g.user["name"], ip)
    resp = Response(vaultcrypt.key_file_text(key), mimetype="text/plain")
    resp.headers["Content-Disposition"] = content_disposition(f"{HOST}-encryption-key.txt")
    return resp


if WRITABLE:
    vaultcrypt.start_sweeper(FILES_DIR, lock=uploads.move_lock, min_free=MIN_FREE, log=log)


# ------------------------------------------------------------ обновление --
# Кнопка «Обновить» для администратора. Сам сайт ничего не обновляет и доступа к Docker
# не имеет: он только оставляет файл-запрос в data/, а проверку и обновление делает
# помощник на сервере от root (deploy/update_helper.py, запускается через systemd).
# Состояние помощник пишет в update-status/status.json — сайт видит его только для чтения.

UPDATE_DIR = Path(os.environ["VAULT_UPDATE_DIR"]) if os.environ.get("VAULT_UPDATE_DIR") else None
UPDATE_REQUESTS = {"check": DATA_DIR / "update-check", "run": DATA_DIR / "update-run"}
UPDATE_NO_ANSWER = 90   # запрос лежит дольше — помощник на сервере, видимо, не запущен


def update_status():
    if UPDATE_DIR is None:
        return None
    try:
        data = json.loads((UPDATE_DIR / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@app.get("/api/update")
@need("a")
def api_update():
    st = update_status()
    pending, waiting = None, 0
    for action, path in UPDATE_REQUESTS.items():
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            continue
        pending, waiting = action, int(age)
    return jsonify(available=st is not None, status=st, pending=pending,
                   no_answer=pending is not None and waiting > UPDATE_NO_ANSWER)


@app.post("/api/update/<action>")
@need("a")
def api_update_request(action):
    if action not in UPDATE_REQUESTS:
        raise not_found()
    st = update_status()
    if st is None:
        raise HttpError(409, "Updating from the site is not set up on this server")
    if st.get("state") in ("checking", "updating"):
        raise HttpError(409, "The update is already running")
    path = UPDATE_REQUESTS[action]
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        os.close(fd)
    log.warning("update %s requested by=%s ip=%s", action, g.user["name"], client_ip())
    return jsonify(ok=True)


# ------------------------------------------------------------- Telegram --
# Привязка аккаунта: сайт выдаёт одноразовую ссылку https://t.me/<бот>?start=<код>,
# бот по ней узнаёт, какой это пользователь.

@app.get("/api/telegram")
@need()
def api_telegram():
    bot = core.bot_username(db())
    u = g.user
    return jsonify(bot=bot, linked=bool(u["tg_id"]), tg_name=u["tg_name"], upload_dir=u["tg_dir"] or "Telegram")


@app.post("/api/telegram/link")
@need()
def api_telegram_link():
    bot = core.bot_username(db())
    if not bot:
        raise HttpError(503, "The Telegram bot is not set up on this server")
    code = core.tg_new_code(db(), g.user["id"])
    return jsonify(bot=bot, code=code, url=f"https://t.me/{bot}?start={code}", expires_in=core.TG_CODE_TTL)


@app.delete("/api/telegram/link")
@need()
def api_telegram_unlink():
    core.tg_unlink(db(), g.user["id"])
    log.info("telegram unlink user=%s", g.user["name"])
    return jsonify(ok=True)


if __name__ == "__main__":
    # Локальный запуск для проверки. На сервере используйте gunicorn (см. README).
    app.run(host=os.environ.get("VAULT_BIND", "127.0.0.1"), port=int(os.environ.get("VAULT_PORT", "8000")),
            threaded=True)
