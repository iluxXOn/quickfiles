#!/usr/bin/env python3
"""vault — настройка и управление пользователями.

Использует только стандартную библиотеку Python, поэтому запускается прямо на сервере
без установки зависимостей (python3 есть в Debian из коробки).

  python3 vaultctl.py init                          первичная настройка: домен + администратор
  python3 vaultctl.py users                         список пользователей
  python3 vaultctl.py useradd [-p ПРАВА] [-d ПАПКА] ИМЯ
  python3 vaultctl.py usermod [-p ПРАВА] [-d ПАПКА] ИМЯ
  python3 vaultctl.py passwd ИМЯ                    задать пароль (например, если забыли)
  python3 vaultctl.py userdel ИМЯ
  python3 vaultctl.py shares                        публичные ссылки на файлы
  python3 vaultctl.py unshare ТОКЕН                 отключить ссылку
  python3 vaultctl.py fixperms                      вернуть правильного владельца files/ и data/
  python3 vaultctl.py domain ДОМЕН                  сменить домен (пусто — без HTTPS)
  python3 vaultctl.py telegram                      подключить Telegram-бота (токен от @BotFather)
  python3 vaultctl.py tglink [ИМЯ]                  ссылка, чтобы привязать Telegram к пользователю
  python3 vaultctl.py tgunlink ИМЯ                  отвязать от пользователя все Telegram-аккаунты

Права — буквы:  r скачивание · w загрузка и создание папок · d удаление и переименование
                s публичные ссылки на файлы (нужно и r) · a администратор (= всё + пользователи)
  useradd -p r anna          только скачивание
  useradd -p rws bob         скачивание, загрузка и ссылки, без удаления
  useradd -p w -d inbox ivan только загрузка, и видит лишь папку files/inbox
"""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

# Параметры scrypt: ~16 МБ памяти на одну проверку пароля.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
MIN_PASSWORD_LEN = 8

PERMS = "rwdsa"
PERM_NAMES = {"r": "download", "w": "upload", "d": "delete", "s": "share", "a": "admin"}
PERM_ALIASES = {"read": "r", "download": "r", "write": "w", "upload": "w", "delete": "d",
                "modify": "d", "share": "s", "link": "s", "links": "s", "admin": "a", "all": "a"}
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")


def files_dir() -> Path:
    return Path(os.environ.get("VAULT_FILES_DIR") or BASE_DIR / "files")


def data_dir() -> Path:
    return Path(os.environ.get("VAULT_DATA_DIR") or BASE_DIR / "data")


def db_path() -> Path:
    return data_dir() / "vault.db"


# ---------------------------------------------------------------- пароли --

def hash_password(password: str) -> str:
    """Формат без символа '$', чтобы значение безопасно жило в .env и БД."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, dk_hex = stored.split(":")
        if algo != "scrypt":
            return False
        n, r, p = int(n), int(r), int(p)
        expected = bytes.fromhex(dk_hex)
        calc = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=n, r=r, p=p,
            dklen=len(expected), maxmem=128 * r * n + 2**20,
        )
        return hmac.compare_digest(calc, expected)
    except (ValueError, TypeError):
        return False


# ------------------------------------------------------------ валидация --

def parse_perms(text: str) -> str:
    """'rw', 'r-d-', 'download,upload', 'admin' -> нормализованная строка из букв rwda."""
    found = set()
    for token in re.split(r"[\s,+]+", (text or "").strip().lower()):
        if not token:
            continue
        if token in PERM_ALIASES:
            found.add(PERM_ALIASES[token])
            continue
        for ch in token:
            if ch in PERMS:
                found.add(ch)
            elif ch != "-":
                raise ValueError(f"unknown permission '{ch}' (use r, w, d, s, a)")
    if "a" in found:
        found = set(PERMS)
    if not found & {"r", "w"}:
        raise ValueError("a user needs at least r (download) or w (upload)")
    if "s" in found and "r" not in found:
        raise ValueError("s (share links) also needs r (download)")
    return "".join(c for c in PERMS if c in found)


def fmt_perms(perms: str) -> str:
    if "a" in perms:
        return PERMS
    return "".join(c if c in perms else "-" for c in PERMS)


def check_username(name: str) -> str:
    name = (name or "").strip().lower()
    if not USERNAME_RE.match(name):
        raise ValueError("invalid user name: use a-z, 0-9, _ . - (up to 32 chars, starts with a letter)")
    return name


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"password is too short (min {MIN_PASSWORD_LEN} characters)")
    if len(password) > 1024:
        raise ValueError("password is too long")


def norm_home(home: str) -> str:
    """Домашняя папка пользователя относительно files/. '' — доступ ко всему хранилищу."""
    parts = [p for p in (home or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if parts and parts[0] == "~":
        parts = parts[1:]
    for p in parts:
        if p == ".." or p.startswith(".") or "\x00" in p:
            raise ValueError(f"invalid home folder: {home}")
    return "/".join(parts)


# ------------------------------------------------------------ база данных --

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    pw          TEXT    NOT NULL,
    perms       TEXT    NOT NULL,
    home        TEXT    NOT NULL DEFAULT '',
    ver         INTEGER NOT NULL DEFAULT 1,     -- растёт при смене пароля: старые сессии гаснут
    created     INTEGER NOT NULL,
    last_login  INTEGER,
    last_ip     TEXT
);
CREATE TABLE IF NOT EXISTS shares (
    token          TEXT    PRIMARY KEY,     -- часть публичной ссылки /s/<token>
    path           TEXT    NOT NULL,        -- путь относительно files/
    uid            INTEGER NOT NULL,        -- кто создал ссылку
    created        INTEGER NOT NULL,
    expires        INTEGER,                 -- NULL — бессрочно
    max_downloads  INTEGER,                 -- NULL — без ограничения
    downloads      INTEGER NOT NULL DEFAULT 0,
    last_download  INTEGER
);
CREATE INDEX IF NOT EXISTS shares_path ON shares (path);
-- Telegram-аккаунты, привязанные к пользователям (один пользователь — сколько угодно аккаунтов)
CREATE TABLE IF NOT EXISTS tg_users (
    tg_id       INTEGER PRIMARY KEY,            -- id пользователя Telegram
    uid         INTEGER NOT NULL,               -- users.id
    ver         INTEGER NOT NULL,               -- users.ver на момент привязки: смена пароля отвязывает
    cwd         TEXT    NOT NULL DEFAULT '',    -- текущая папка в боте (куда сохраняются файлы)
    tg_name     TEXT,
    linked      INTEGER NOT NULL
);
-- одноразовые коды привязки (хранится только sha256 кода)
CREATE TABLE IF NOT EXISTS tg_codes (
    code_hash   TEXT    PRIMARY KEY,
    uid         INTEGER NOT NULL,
    expires     INTEGER NOT NULL
);
"""


def open_db(path=None, create: bool = False) -> sqlite3.Connection:
    path = Path(path or db_path())
    existed = path.exists()
    if not create and not existed:
        raise FileNotFoundError(f"database not found: {path} (run: python3 vaultctl.py init)")
    con = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 15000")
    if create:
        con.executescript(SCHEMA)
        if not existed:
            os.chmod(path, 0o600)  # в базе хеши паролей — читать её может только владелец
    return con


def get_user(con, name: str):
    return con.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()


def get_user_by_id(con, uid: int):
    return con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()


def list_users(con):
    return con.execute("SELECT * FROM users ORDER BY name").fetchall()


def admin_count(con) -> int:
    return con.execute("SELECT COUNT(*) FROM users WHERE perms LIKE '%a%'").fetchone()[0]


def create_user(con, name: str, password: str, perms: str = "r", home: str = ""):
    name = check_username(name)
    check_password(password)
    perms = parse_perms(perms)
    home = norm_home(home)
    try:
        con.execute("INSERT INTO users (name, pw, perms, home, created) VALUES (?, ?, ?, ?, ?)",
                    (name, hash_password(password), perms, home, int(time.time())))
    except sqlite3.IntegrityError:
        raise ValueError(f"user '{name}' already exists")
    return get_user(con, name)


def update_user(con, name: str, *, perms=None, home=None, password=None):
    user = get_user(con, check_username(name))
    if not user:
        raise ValueError(f"user '{name}' does not exist")
    if perms is not None:
        perms = parse_perms(perms)
        if "a" in user["perms"] and "a" not in perms and admin_count(con) <= 1:
            raise ValueError("cannot take admin rights from the last admin")
    if home is not None:
        home = norm_home(home)
    if password is not None:
        check_password(password)
    if perms is not None:
        con.execute("UPDATE users SET perms = ? WHERE id = ?", (perms, user["id"]))
    if home is not None:
        con.execute("UPDATE users SET home = ? WHERE id = ?", (home, user["id"]))
    if password is not None:
        con.execute("UPDATE users SET pw = ?, ver = ver + 1 WHERE id = ?", (hash_password(password), user["id"]))
        forget_telegram(con, user["id"])  # смена пароля завершает все сессии, в том числе в Telegram
    return get_user(con, user["name"])


def delete_user(con, name: str) -> None:
    user = get_user(con, check_username(name))
    if not user:
        raise ValueError(f"user '{name}' does not exist")
    if "a" in user["perms"] and admin_count(con) <= 1:
        raise ValueError("cannot delete the last admin")
    con.execute("DELETE FROM users WHERE id = ?", (user["id"],))
    con.execute("DELETE FROM shares WHERE uid = ?", (user["id"],))  # его ссылки перестают работать
    forget_telegram(con, user["id"])


def record_login(con, uid: int, ip: str) -> None:
    con.execute("UPDATE users SET last_login = ?, last_ip = ? WHERE id = ?", (int(time.time()), ip, uid))


# ------------------------------------------------------- публичные ссылки --

def create_share(con, path: str, uid: int, expires=None, max_downloads=None):
    token = secrets.token_urlsafe(12)  # 96 бит — подобрать невозможно
    con.execute("INSERT INTO shares (token, path, uid, created, expires, max_downloads) VALUES (?, ?, ?, ?, ?, ?)",
                (token, path, uid, int(time.time()), expires, max_downloads))
    return get_share(con, token)


def get_share(con, token: str):
    return con.execute("SELECT * FROM shares WHERE token = ?", (token,)).fetchone()


def list_shares(con, uid=None, path=None):
    sql = "SELECT s.*, u.name AS owner FROM shares s LEFT JOIN users u ON u.id = s.uid WHERE 1=1"
    args = []
    if uid is not None:
        sql += " AND s.uid = ?"
        args.append(uid)
    if path is not None:
        sql += " AND s.path = ?"
        args.append(path)
    return con.execute(sql + " ORDER BY s.created DESC", args).fetchall()


def delete_share(con, token: str) -> None:
    con.execute("DELETE FROM shares WHERE token = ?", (token,))


def share_paths_moved(con, old: str, new: str) -> None:
    """Файл/папку переименовали или переместили — ссылки едут следом."""
    for row in con.execute("SELECT token, path FROM shares").fetchall():
        p = row["path"]
        if p == old or p.startswith(old + "/"):
            con.execute("UPDATE shares SET path = ? WHERE token = ?", (new + p[len(old):], row["token"]))


def share_paths_removed(con, path: str) -> None:
    for row in con.execute("SELECT token, path FROM shares").fetchall():
        if row["path"] == path or row["path"].startswith(path + "/"):
            delete_share(con, row["token"])


def forget_telegram(con, uid: int) -> None:
    con.execute("DELETE FROM tg_users WHERE uid = ?", (uid,))
    con.execute("DELETE FROM tg_codes WHERE uid = ?", (uid,))


# ------------------------------------------------------- Telegram-бот --

TG_CODE_TTL = 10 * 60                     # код привязки действует 10 минут
TG_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{30,64}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def env_value(name: str, default: str = "") -> str:
    """Переменная окружения, а без неё — значение из .env (для запуска утилиты на сервере)."""
    value = os.environ.get(name)
    if value is None:
        value = read_env().get(name, default)
    return value.strip()


def tg_bot_username() -> str:
    return env_value("TG_BOT_USERNAME").lstrip("@")


def tg_deep_link(code: str) -> str:
    return f"https://t.me/{tg_bot_username()}?start={code}"


def public_url() -> str:
    """Адрес сайта для ссылок, которые выдаёт бот: VAULT_PUBLIC_URL или https://DOMAIN."""
    url = env_value("VAULT_PUBLIC_URL").rstrip("/")
    if url:
        return url
    domain = env_value("DOMAIN")
    return f"https://{domain}" if domain and not domain.startswith(":") else ""


def tg_new_code(con, uid: int, ttl: int = TG_CODE_TTL) -> str:
    """Одноразовый код для ссылки t.me/<бот>?start=<код>."""
    now = int(time.time())
    con.execute("DELETE FROM tg_codes WHERE expires < ?", (now,))
    code = secrets.token_urlsafe(18)  # 24 символа A-Z a-z 0-9 _ - : подходят для параметра start
    con.execute("INSERT INTO tg_codes (code_hash, uid, expires) VALUES (?, ?, ?)", (_sha(code), uid, now + ttl))
    return code


def tg_redeem_code(con, code: str, tg_id: int, tg_name: str = ""):
    """Привязывает Telegram-аккаунт по коду. Возвращает пользователя или None (код неверный,
    просрочен или уже использован)."""
    if not TOKEN_RE.match(code or ""):
        return None
    h, now = _sha(code), int(time.time())
    row = con.execute("SELECT uid FROM tg_codes WHERE code_hash = ? AND expires >= ?", (h, now)).fetchone()
    # DELETE решает гонку: код срабатывает ровно один раз
    if row is None or con.execute("DELETE FROM tg_codes WHERE code_hash = ?", (h,)).rowcount != 1:
        return None
    user = get_user_by_id(con, row["uid"])
    if user is None:
        return None
    con.execute(
        "INSERT INTO tg_users (tg_id, uid, ver, cwd, tg_name, linked) VALUES (?, ?, ?, '', ?, ?) "
        "ON CONFLICT(tg_id) DO UPDATE SET uid = excluded.uid, ver = excluded.ver, cwd = '', "
        "tg_name = excluded.tg_name, linked = excluded.linked",
        (tg_id, user["id"], user["ver"], (tg_name or "")[:64], now))
    return user


def tg_get(con, tg_id: int):
    """(пользователь, привязка) для Telegram-аккаунта или (None, None). Привязка гаснет, если
    пользователя удалили или сменили ему пароль."""
    link = con.execute("SELECT * FROM tg_users WHERE tg_id = ?", (tg_id,)).fetchone()
    if link is None:
        return None, None
    user = get_user_by_id(con, link["uid"])
    if user is None or user["ver"] != link["ver"]:
        con.execute("DELETE FROM tg_users WHERE tg_id = ?", (tg_id,))
        return None, None
    return user, link


def tg_set_cwd(con, tg_id: int, cwd: str) -> None:
    con.execute("UPDATE tg_users SET cwd = ? WHERE tg_id = ?", (cwd, tg_id))


def tg_unlink(con, tg_id: int) -> int:
    return con.execute("DELETE FROM tg_users WHERE tg_id = ?", (tg_id,)).rowcount


def tg_unlink_user(con, uid: int) -> int:
    return con.execute("DELETE FROM tg_users WHERE uid = ?", (uid,)).rowcount


def tg_links_for(con, uid: int):
    return con.execute("SELECT t.* FROM tg_users t JOIN users u ON u.id = t.uid AND u.ver = t.ver "
                       "WHERE t.uid = ? ORDER BY t.linked", (uid,)).fetchall()


def tg_call(token: str, method: str, params: dict | None = None, timeout: float = 20) -> dict:
    """Запрос к облачному Bot API (только стандартная библиотека)."""
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"ok": False, "description": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "network": True, "description": str(getattr(e, "reason", e))}


# ------------------------------------------------------------------ .env --

def read_env(path: Path = ENV_FILE) -> dict:
    values = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def write_env(updates: dict, path: Path = ENV_FILE) -> None:
    """Обновляет ключи на месте, сохраняя комментарии. Значение None удаляет ключ."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = ["# vault — настройки. Создано vaultctl.py. Не публикуйте этот файл."]
    pending = dict(updates)
    result = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in pending:
            value = pending.pop(key)
            if value is not None:
                result.append(f"{key}={value}")
            continue
        result.append(line)
    result += [f"{k}={v}" for k, v in pending.items() if v is not None]
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(result) + "\n")
    os.replace(tmp, path)


def load_env_into_os(path: Path = ENV_FILE) -> None:
    """Подхватывает .env при запуске без docker/systemd. Уже заданные переменные важнее."""
    for key, value in read_env(path).items():
        os.environ.setdefault(key, value)


# ------------------------------------------------------- владелец файлов --

def owner_ids():
    env = read_env()
    try:
        return int(env["VAULT_UID"]), int(env["VAULT_GID"])
    except (KeyError, ValueError):
        return None


def fix_owner(*paths, recursive: bool = False) -> None:
    """Если утилиту запустили от root, файлы, которые она создала, отдаём пользователю,
    от имени которого работает сайт (VAULT_UID/VAULT_GID из .env)."""
    ids = owner_ids()
    if ids is None or getattr(os, "geteuid", lambda: -1)() != 0:
        return
    for p in paths:
        p = Path(p)
        if not p.exists():
            continue
        os.chown(p, *ids, follow_symlinks=False)
        if recursive and p.is_dir():
            for root, dirs, files in os.walk(p):
                for name in dirs + files:
                    os.chown(os.path.join(root, name), *ids, follow_symlinks=False)


def ensure_home(home: str) -> None:
    """Создаёт домашнюю папку пользователя внутри files/, если её нет."""
    if not home:
        return
    p = files_dir()
    for part in home.split("/"):
        p = p / part
        if not p.exists():
            p.mkdir(mode=0o755)
            fix_owner(p)


# ------------------------------------------------------------------- CLI --

def die(message: str):
    sys.exit(f"vaultctl: {message}")


def ask_new_password(who: str) -> str:
    if not sys.stdin.isatty():
        pw = sys.stdin.readline().rstrip("\r\n")
        try:
            check_password(pw)
        except ValueError as e:
            die(str(e))
        return pw
    while True:
        pw = getpass.getpass(f"Новый пароль для {who}: ")
        try:
            check_password(pw)
        except ValueError:
            print(f"  Минимум {MIN_PASSWORD_LEN} символов. Лучше 14+ или фраза из нескольких слов.")
            continue
        if getpass.getpass("Повторите пароль: ") != pw:
            print("  Пароли не совпадают, ещё раз.")
            continue
        return pw


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return True
    return input(question).strip().lower() in ("y", "yes", "д", "да")


def cli_db():
    try:
        return open_db(create=True) if db_path().exists() else open_db()
    except FileNotFoundError as e:
        die(str(e))


def clean_domain(domain: str) -> str:
    domain = (domain or "").strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
    if domain and domain != ":80" and not re.fullmatch(r"[a-z0-9.-]+", domain):
        die(f"invalid domain: {domain!r} (example: files.example.com)")
    return domain


def cmd_init(a) -> None:
    env = read_env()
    tty = sys.stdin.isatty()
    if env.get("VAULT_SECRET_KEY") and db_path().exists() and tty:
        if not confirm("Уже настроено. Перенастроить домен и администратора? [y/N] "):
            return
    domain = a.domain
    if domain is None:
        current = env.get("DOMAIN", "")
        current = "" if current == ":80" else current
        if tty:
            hint = f" [{current}]" if current else ""
            domain = input(f"Домен сайта, например files.example.com (Enter — без домена){hint}: ").strip() or current
        else:
            domain = current
    domain = clean_domain(domain)
    https = bool(domain) and domain != ":80"

    admin = a.admin
    if admin is None:
        admin = (input("Имя администратора [admin]: ").strip() if tty else "") or "admin"
    try:
        admin = check_username(admin)
    except ValueError as e:
        die(str(e))
    password = ask_new_password(admin)

    st = BASE_DIR.stat()  # сайт будет работать от имени владельца папки проекта
    write_env({
        "DOMAIN": domain if https else ":80",
        "VAULT_SECRET_KEY": env.get("VAULT_SECRET_KEY") or secrets.token_hex(32),
        "VAULT_COOKIE_SECURE": "1" if https else "0",
        "VAULT_TRUST_PROXY": env.get("VAULT_TRUST_PROXY", "1"),
        "VAULT_UID": str(st.st_uid),
        "VAULT_GID": str(st.st_gid),
        "VAULT_PASSWORD_HASH": None,  # пароль из первой версии больше не используется
    })
    files_dir().mkdir(exist_ok=True)
    data_dir().mkdir(mode=0o700, exist_ok=True)
    con = open_db(create=True)
    if get_user(con, admin):
        update_user(con, admin, perms="a", password=password)
    else:
        create_user(con, admin, password, "a")
    con.close()
    fix_owner(files_dir(), data_dir(), db_path())

    print(f"\nГотово. Настройки: {ENV_FILE}, пользователи: {db_path()}")
    print(f"Администратор: {admin} (все права). Остальных пользователей можно создавать прямо на сайте: useradd")
    if https:
        print(f"Сайт будет доступен по адресу https://{domain}")
    else:
        print("ВНИМАНИЕ: без домена сайт работает по HTTP — пароли идут по сети открытым текстом.\n"
              "Для HTTPS привяжите домен (A-запись на IP сервера) и запустите init ещё раз.")


def cmd_users(_a) -> None:
    con = cli_db()
    rows = list_users(con)
    print(f"{'USER':<16} {'PERMS':<6} {'HOME':<20} {'TG':<3} LAST LOGIN   "
          "(r скачать w загрузить d удалять s ссылки a админ; TG — привязано Telegram-аккаунтов)")
    for u in rows:
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(u["last_login"])) if u["last_login"] else "never"
        if u["last_ip"]:
            last += f" from {u['last_ip']}"
        tg = len(tg_links_for(con, u["id"])) or "-"
        print(f"{u['name']:<16} {fmt_perms(u['perms']):<6} {'/' + u['home']:<20} {tg!s:<3} {last}")


def cmd_useradd(a) -> None:
    con = cli_db()
    try:
        name = check_username(a.name)
        perms = parse_perms(a.perms)
        home = norm_home(a.home)
    except ValueError as e:
        die(str(e))
    if get_user(con, name):
        die(f"user '{name}' already exists")
    try:
        user = create_user(con, name, ask_new_password(name), perms, home)
    except ValueError as e:
        die(str(e))
    ensure_home(home)
    fix_owner(db_path())
    print(f"Создан пользователь {user['name']}: права {fmt_perms(user['perms'])}, папка /{user['home']}")


def cmd_usermod(a) -> None:
    if a.perms is None and a.home is None:
        die("nothing to change: use -p PERMS and/or -d FOLDER")
    con = cli_db()
    try:
        user = update_user(con, a.name, perms=a.perms, home=a.home)
    except ValueError as e:
        die(str(e))
    ensure_home(user["home"])
    print(f"{user['name']}: права {fmt_perms(user['perms'])}, папка /{user['home']}")


def cmd_passwd(a) -> None:
    con = cli_db()
    if not get_user(con, a.name.lower()):
        die(f"user '{a.name}' does not exist")
    try:
        update_user(con, a.name, password=ask_new_password(a.name))
    except ValueError as e:
        die(str(e))
    print("Пароль изменён. Открытые сессии этого пользователя завершены.")


def cmd_userdel(a) -> None:
    con = cli_db()
    if not a.yes and not confirm(f"Удалить пользователя {a.name}? Его файлы останутся. [y/N] "):
        return
    try:
        delete_user(con, a.name)
    except ValueError as e:
        die(str(e))
    print(f"Пользователь {a.name} удалён.")


def cmd_shares(_a) -> None:
    con = cli_db()
    rows = list_shares(con)
    if not rows:
        print("Публичных ссылок нет.")
        return
    print(f"{'TOKEN':<18} {'OWNER':<12} {'DOWNLOADS':<10} {'EXPIRES':<17} PATH")
    for s in rows:
        exp = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["expires"])) if s["expires"] else "never"
        dl = f"{s['downloads']}/{s['max_downloads']}" if s["max_downloads"] else str(s["downloads"])
        print(f"{s['token']:<18} {s['owner'] or '?':<12} {dl:<10} {exp:<17} /{s['path']}")


def cmd_unshare(a) -> None:
    con = cli_db()
    if not get_share(con, a.token):
        die(f"no such link: {a.token}")
    delete_share(con, a.token)
    print("Ссылка отключена.")


def cmd_fixperms(_a) -> None:
    ids = owner_ids()
    if ids is None:
        die("VAULT_UID/VAULT_GID not found in .env (run init first)")
    if getattr(os, "geteuid", lambda: -1)() != 0:
        die("run as root: sudo python3 vaultctl.py fixperms")
    fix_owner(files_dir(), data_dir(), recursive=True)
    print(f"Владелец files/ и data/ теперь uid={ids[0]} gid={ids[1]}")


def cmd_domain(a) -> None:
    if not read_env().get("VAULT_SECRET_KEY"):
        die("not configured yet: run python3 vaultctl.py init")
    domain = clean_domain(a.domain)
    https = bool(domain) and domain != ":80"
    write_env({"DOMAIN": domain if https else ":80", "VAULT_COOKIE_SECURE": "1" if https else "0"})
    print(f"Домен: {domain}. Примените: docker compose up -d" if https else
          "Сайт будет работать без домена, по HTTP. Примените: docker compose up -d")


BOTFATHER_HELP = """
Как создать бота (1 минута):
  1. Откройте в Telegram @BotFather: https://t.me/BotFather
  2. Отправьте ему команду /newbot
  3. Введите имя бота — любое, например «Мои файлы»
  4. Введите username — латиницей, в конце обязательно «bot», например myfiles_bot
  5. BotFather пришлёт токен вида 1234567890:AAH...  — скопируйте его и вставьте ниже.
  Токен — это пароль бота: никому его не показывайте. Если он утёк — в @BotFather
  выберите /revoke и запустите эту команду ещё раз с новым токеном.
"""

BIGFILES_HELP = """
Обычный Bot API Telegram позволяет боту принимать файлы до 20 МБ и отправлять до 50 МБ.
Файлы крупнее бот всё равно выдаст — временной ссылкой на скачивание с сайта.
Чтобы бот сам принимал и отправлял файлы до 2 ГБ, рядом запускается свой сервер Bot API
(контейнер tgapi). Ему нужны api_id и api_hash вашего аккаунта Telegram:
  1. Войдите на https://my.telegram.org (номер телефона, код придёт в Telegram)
  2. Откройте «API development tools»
  3. Заполните App title и Short name (любые, например quickfiles), нажмите Create application
  4. Скопируйте «App api_id» (число) и «App api_hash» (32 символа)
"""


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    answer = input(f"{question}{hint}: ").strip()
    return answer or default


def ask_yes(question: str, default: bool = False) -> bool:
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes", "д", "да")


def cmd_telegram(a) -> None:
    env = read_env()
    if not env.get("VAULT_SECRET_KEY"):
        die("not configured yet: run python3 vaultctl.py init")
    if a.off:
        write_env({"COMPOSE_PROFILES": None, "TG_LOCAL_API": None})
        print("Бот выключен в настройках. Остановите контейнеры:\n"
              "  docker compose --profile bot --profile bigfiles rm -sf bot tgapi")
        return
    if not sys.stdin.isatty():
        die("this command is interactive: run it in a terminal")

    old_token = env.get("TG_BOT_TOKEN", "")
    old_local = env.get("TG_LOCAL_API") == "1"
    current = env.get("TG_BOT_USERNAME", "")
    print(BOTFATHER_HELP)
    username = ""
    for _ in range(5):
        prompt = "Токен бота (ввод не отображается)"
        prompt += f", Enter — оставить @{current}: " if old_token else ": "
        token = getpass.getpass(prompt).strip() or old_token
        if not TG_TOKEN_RE.match(token):
            print("  Это не похоже на токен. Он выглядит так: 1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
            continue
        if token == old_token and old_local and current:
            username = current  # бот уже работает через свой сервер Bot API: облачный getMe не нужен
            break
        me = tg_call(token, "getMe")
        if me.get("ok"):
            username = me["result"]["username"]
            print(f"  ✓ Бот найден: @{username} ({me['result'].get('first_name', '')})")
            break
        if me.get("network"):
            print(f"  Не удалось связаться с api.telegram.org: {me['description']}")
            if ask_yes("  Сохранить токен без проверки?"):
                username = ask("  Username бота (без @)").lstrip("@")
                if username:
                    break
            continue
        print(f"  Telegram ответил: {me.get('description', 'ошибка')}. Проверьте токен и вставьте ещё раз.")
    if not username:
        die("бот не настроен")

    print(BIGFILES_HELP)
    local = ask_yes("Включить файлы до 2 ГБ через свой сервер Bot API?", default=old_local)
    updates = {"TG_BOT_TOKEN": token, "TG_BOT_USERNAME": username, "COMPOSE_PROFILES": "bot"}
    if local:
        api_id = ask("api_id", env.get("TG_API_ID", ""))
        while not api_id.isdigit():
            api_id = ask("  api_id — это число, например 1234567")
        api_hash = getpass.getpass("api_hash (ввод не отображается"
                                   + (", Enter — оставить текущий): " if env.get("TG_API_HASH") else "): ")).strip()
        api_hash = api_hash or env.get("TG_API_HASH", "")
        while not re.fullmatch(r"[0-9a-f]{32}", api_hash):
            api_hash = getpass.getpass("  api_hash — 32 символа 0-9 a-f: ").strip().lower()
        updates.update(TG_API_ID=api_id, TG_API_HASH=api_hash, TG_LOCAL_API="1", COMPOSE_PROFILES="bot,bigfiles")
        if not old_local or token != old_token:
            # Telegram требует «выйти» из облачного Bot API, прежде чем бот заработает на своём сервере.
            r = tg_call(token, "logOut")
            if r.get("ok"):
                print("  ✓ Бот переключён на свой сервер Bot API")
            else:
                print(f"  ! logOut не удался ({r.get('description')}). Если бот не будет получать сообщения,\n"
                      f"    выполните эту команду ещё раз.")
        tgapi = BASE_DIR / "tgapi"
        tgapi.mkdir(mode=0o700, exist_ok=True)
        fix_owner(tgapi)
    else:
        updates["TG_LOCAL_API"] = None
        if old_local:
            print("  Бот вернётся на облачный Bot API. Telegram пускает обратно не раньше чем через 10 минут\n"
                  "  после переключения — если бот сразу не отвечает, просто подождите.")
    write_env(updates)
    print(f"\nГотово: @{username}. Запустите: docker compose up -d --build")
    print("Затем привяжите свой Telegram: на сайте меню профиля → «Telegram bot…»,\n"
          "или на сервере: python3 vaultctl.py tglink")


def cmd_tglink(a) -> None:
    if not tg_bot_username():
        die("Telegram bot is not configured: run python3 vaultctl.py telegram")
    con = cli_db()
    if a.name:
        user = get_user(con, a.name.strip().lower())
        if not user:
            die(f"user '{a.name}' does not exist")
    else:
        user = con.execute("SELECT * FROM users WHERE perms LIKE '%a%' ORDER BY id LIMIT 1").fetchone()
        if not user:
            die("no admin user found")
    code = tg_new_code(con, user["id"], a.ttl * 60)
    print(f"Привязать Telegram к пользователю {user['name']} (ссылка одноразовая, действует {a.ttl} мин):")
    print(f"  {tg_deep_link(code)}")
    print(f"Или отправьте боту @{tg_bot_username()} сообщение:  /start {code}")


def cmd_tgunlink(a) -> None:
    con = cli_db()
    user = get_user(con, a.name.strip().lower())
    if not user:
        die(f"user '{a.name}' does not exist")
    n = tg_unlink_user(con, user["id"])
    print(f"{user['name']}: отвязано Telegram-аккаунтов: {n}")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="vaultctl.py", description="vault: настройка и пользователи",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 2)[-1])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="первичная настройка: домен и администратор")
    p.add_argument("--domain", help="домен (пусто — без HTTPS)")
    p.add_argument("--admin", help="имя администратора (по умолчанию admin)")
    p.set_defaults(func=cmd_init)

    sub.add_parser("users", help="список пользователей").set_defaults(func=cmd_users)

    p = sub.add_parser("useradd", help="создать пользователя")
    p.add_argument("-p", "--perms", default="r", help="права: r, w, d, s, a (по умолчанию r)")
    p.add_argument("-d", "--home", default="", help="папка внутри files/, которой ограничен пользователь")
    p.add_argument("name")
    p.set_defaults(func=cmd_useradd)

    p = sub.add_parser("usermod", help="изменить права или папку")
    p.add_argument("-p", "--perms")
    p.add_argument("-d", "--home", help="'/' — доступ ко всем файлам")
    p.add_argument("name")
    p.set_defaults(func=cmd_usermod)

    p = sub.add_parser("passwd", help="задать пароль пользователю")
    p.add_argument("name")
    p.set_defaults(func=cmd_passwd)

    p = sub.add_parser("userdel", help="удалить пользователя")
    p.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждение")
    p.add_argument("name")
    p.set_defaults(func=cmd_userdel)

    sub.add_parser("shares", help="список публичных ссылок").set_defaults(func=cmd_shares)
    p = sub.add_parser("unshare", help="отключить публичную ссылку")
    p.add_argument("token")
    p.set_defaults(func=cmd_unshare)

    sub.add_parser("fixperms", help="вернуть владельца files/ и data/").set_defaults(func=cmd_fixperms)

    p = sub.add_parser("domain", help="сменить домен сайта")
    p.add_argument("domain", nargs="?", default="", help="домен (пусто — без HTTPS)")
    p.set_defaults(func=cmd_domain)

    p = sub.add_parser("telegram", help="подключить Telegram-бота")
    p.add_argument("--off", action="store_true", help="выключить бота")
    p.set_defaults(func=cmd_telegram)

    p = sub.add_parser("tglink", help="ссылка для привязки Telegram к пользователю")
    p.add_argument("--ttl", type=int, default=10, help="сколько минут действует ссылка (по умолчанию 10)")
    p.add_argument("name", nargs="?", help="пользователь (по умолчанию — первый администратор)")
    p.set_defaults(func=cmd_tglink)

    p = sub.add_parser("tgunlink", help="отвязать Telegram от пользователя")
    p.add_argument("name")
    p.set_defaults(func=cmd_tgunlink)


    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
