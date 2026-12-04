#!/usr/bin/env python3
"""vault — настройка и управление пользователями.

Использует только стандартную библиотеку Python, поэтому запускается прямо на сервере
без установки зависимостей (python3 есть в Debian из коробки).

  python3 vaultctl.py init                          первичная настройка: домен + администратор
  python3 vaultctl.py users                         список пользователей
  python3 vaultctl.py useradd [-p ПРАВА] [-d ПАПКА] ИМЯ
  python3 vaultctl.py usermod [-p ПРАВА] [-d ПАПКА] ИМЯ
  python3 vaultctl.py passwd ИМЯ                    задать пароль (заодно завершает все сеансы)
  python3 vaultctl.py logout ИМЯ                    завершить все сеансы пользователя на сайте
  python3 vaultctl.py 2fa-off ИМЯ                   отключить вход по коду из приложения (если потерян телефон)
  python3 vaultctl.py userdel ИМЯ
  python3 vaultctl.py shares                        публичные ссылки на файлы
  python3 vaultctl.py unshare ТОКЕН                 отключить ссылку
  python3 vaultctl.py tglink ИМЯ                    ссылка для привязки Telegram-бота к пользователю
  python3 vaultctl.py tgunlink ИМЯ                  отвязать Telegram
  python3 vaultctl.py fixperms                      вернуть правильного владельца files/ и data/
  python3 vaultctl.py key                           ключ шифрования — сохраните его копию!
  python3 vaultctl.py encrypt                       зашифровать то, что ещё не зашифровано (сайт делает это сам)
  python3 vaultctl.py export ПУТЬ КУДА              расшифрованная копия файла или папки из files/
  python3 vaultctl.py decrypt-all                   снять шифрование со всех файлов

Команды encrypt, export и decrypt-all нужен пакет cryptography: apt install python3-cryptography
(или запускайте их в контейнере: docker compose exec vault python vaultctl.py ...).

Права — буквы:  r скачивание · w загрузка и создание папок · d удаление и переименование
                s публичные ссылки на файлы (нужно и r) · a администратор (= всё + пользователи)
  useradd -p r anna          только скачивание
  useradd -p rws bob         скачивание, загрузка и ссылки, без удаления
  useradd -p w -d inbox ivan только загрузка, и видит лишь папку files/inbox
"""
import argparse
import base64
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
from pathlib import Path
from urllib.parse import quote

from i18n import M, tr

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
                raise ValueError(M("Unknown permission “{0}” (use r, w, d, s, a)", ch))
    if "a" in found:
        found = set(PERMS)
    if not found & {"r", "w"}:
        raise ValueError("At least one permission is needed: “Download” (r) or “Upload” (w)")
    if "s" in found and "r" not in found:
        raise ValueError("The “Share” permission (s) also needs “Download” (r)")
    return "".join(c for c in PERMS if c in found)


def fmt_perms(perms: str) -> str:
    if "a" in perms:
        return PERMS
    return "".join(c if c in perms else "-" for c in PERMS)


def check_username(name: str) -> str:
    name = (name or "").strip().lower()
    if not USERNAME_RE.match(name):
        raise ValueError("Invalid user name: use letters a-z, digits and _ . - (up to 32 characters, starting with a letter)")
    return name


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(M("Password is too short (at least {0} characters)", MIN_PASSWORD_LEN))
    if len(password) > 1024:
        raise ValueError("Password is too long")


def norm_home(home: str) -> str:
    """Домашняя папка пользователя относительно files/. '' — доступ ко всему хранилищу."""
    parts = [p for p in (home or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if parts and parts[0] == "~":
        parts = parts[1:]
    for p in parts:
        if p == ".." or p.startswith(".") or "\x00" in p:
            raise ValueError(M("Invalid folder: {0}", home))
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
CREATE TABLE IF NOT EXISTS tg_codes (         -- одноразовые коды привязки Telegram (10 минут)
    code     TEXT    PRIMARY KEY,
    uid      INTEGER NOT NULL,
    expires  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (             -- служебные значения (например, имя бота)
    key    TEXT PRIMARY KEY,
    value  TEXT
);
CREATE TABLE IF NOT EXISTS transfers (        -- «передачи»: гость загружает файлы по ссылке и получает ссылку на скачивание
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token       TEXT    NOT NULL UNIQUE,      -- ссылка для отправки файлов /u/<token>
    dl_token    TEXT    UNIQUE,               -- ссылка на скачивание /t/<dl_token> (появляется после отправки)
    uid         INTEGER NOT NULL,             -- администратор, который создал передачу
    label       TEXT    NOT NULL DEFAULT '',  -- подпись, например «от Анны»
    max_bytes   INTEGER,                      -- NULL — без ограничения
    days        INTEGER NOT NULL,             -- сколько дней живут ссылка и файлы
    base        TEXT    NOT NULL,             -- папка для передач («Передачи» / «Transfers»)
    created     INTEGER NOT NULL,
    expires     INTEGER NOT NULL,             -- до какого времени можно отправить файлы
    path        TEXT,                         -- папка с файлами относительно files/
    state       TEXT    NOT NULL DEFAULT 'open',  -- open -> sending -> done
    sender      TEXT,                         -- sha256 секрета браузера, который отправляет файлы
    active      INTEGER,                      -- последняя активность отправителя
    files       INTEGER NOT NULL DEFAULT 0,
    bytes       INTEGER NOT NULL DEFAULT 0,
    done_at     INTEGER,
    delete_at   INTEGER,                      -- когда удалить файлы и ссылку
    downloads   INTEGER NOT NULL DEFAULT 0,
    notified    INTEGER NOT NULL DEFAULT 0    -- бот уже сообщил администратору
);
CREATE TABLE IF NOT EXISTS sessions (         -- входы на сайт: «Выйти» и «Завершить сеанс» действуют сразу
    id       TEXT    PRIMARY KEY,             -- sha256 токена из cookie (сам токен не хранится)
    pid      TEXT    NOT NULL UNIQUE,         -- короткий id для списка сеансов
    uid      INTEGER NOT NULL,
    created  INTEGER NOT NULL,
    seen     INTEGER NOT NULL,                -- последняя активность
    ip       TEXT,                            -- последний адрес
    agent    TEXT,                            -- браузер и система, кратко
    prev     TEXT                             -- предыдущий вход «время|ip» — для приветствия
);
CREATE INDEX IF NOT EXISTS sessions_uid ON sessions (uid);
CREATE TABLE IF NOT EXISTS known_ips (        -- адреса, с которых пользователь уже входил
    uid   INTEGER NOT NULL,
    ip    TEXT    NOT NULL,
    last  INTEGER NOT NULL,
    PRIMARY KEY (uid, ip)
);
"""

# колонки, добавленные в новых версиях: (таблица, колонка, тип)
MIGRATIONS = [
    ("users", "tg_id", "INTEGER"),     # id Telegram-аккаунта, привязанного к пользователю
    ("users", "tg_name", "TEXT"),      # @username для отображения
    ("users", "tg_dir", "TEXT"),       # куда бот складывает присланные файлы
    ("users", "tg_lang", "TEXT"),      # язык Telegram (en/ru) — для уведомлений бота
    ("shares", "last_ip", "TEXT"),     # откуда начали последнее скачивание (докачка — только оттуда)
    ("users", "totp_secret", "TEXT"),  # ключ приложения-аутентификатора (base32); NULL — вход без кода
    ("users", "totp_last", "INTEGER"), # номер последнего принятого 30-секундного шага: код не примут дважды
    ("users", "totp_codes", "TEXT"),   # JSON-список sha256 запасных кодов (каждый — один раз)
]


def migrate(con) -> None:
    for table, column, kind in MIGRATIONS:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            except sqlite3.OperationalError:
                pass  # параллельно добавил другой процесс (сайт или бот)
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_tg ON users (tg_id) WHERE tg_id IS NOT NULL")


def open_db(path=None, create: bool = False) -> sqlite3.Connection:
    path = Path(path or db_path())
    existed = path.exists()
    if not create and not existed:
        raise FileNotFoundError(f"база не найдена: {path} (запустите ./install.sh или python3 vaultctl.py init)")
    con = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 15000")
    if create:
        con.executescript(SCHEMA)
        migrate(con)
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
        raise ValueError(M("User “{0}” already exists", name))
    return get_user(con, name)


def update_user(con, name: str, *, perms=None, home=None, password=None, keep_session=None):
    """Смена пароля завершает все сеансы пользователя, кроме keep_session (id текущего сеанса)."""
    user = get_user(con, check_username(name))
    if not user:
        raise ValueError(M("No such user: “{0}”", name))
    if perms is not None:
        perms = parse_perms(perms)
        if "a" in user["perms"] and "a" not in perms and admin_count(con) <= 1:
            raise ValueError("Cannot take admin rights from the last administrator")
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
        end_sessions(con, user["id"], keep=keep_session)
    return get_user(con, user["name"])


def delete_user(con, name: str) -> None:
    user = get_user(con, check_username(name))
    if not user:
        raise ValueError(M("No such user: “{0}”", name))
    if "a" in user["perms"] and admin_count(con) <= 1:
        raise ValueError("Cannot delete the last administrator")
    con.execute("DELETE FROM users WHERE id = ?", (user["id"],))
    con.execute("DELETE FROM shares WHERE uid = ?", (user["id"],))  # его ссылки перестают работать
    end_sessions(con, user["id"])
    con.execute("DELETE FROM known_ips WHERE uid = ?", (user["id"],))


def meta_get(con, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(con, key: str, value) -> None:
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))


# ---------------------------------------------------------------- Telegram --

TG_CODE_TTL = 600


def tg_new_code(con, uid: int) -> str:
    """Одноразовый код для привязки: https://t.me/<bot>?start=<code>."""
    now = int(time.time())
    con.execute("DELETE FROM tg_codes WHERE expires < ? OR uid = ?", (now, uid))
    code = "link-" + secrets.token_urlsafe(18)   # не длиннее 64 символов — ограничение Telegram
    con.execute("INSERT INTO tg_codes (code, uid, expires) VALUES (?, ?, ?)", (code, uid, now + TG_CODE_TTL))
    return code


def tg_use_code(con, code: str, tg_id: int, tg_name: str):
    """Привязывает Telegram-аккаунт по коду. Возвращает пользователя или None."""
    row = con.execute("SELECT uid FROM tg_codes WHERE code = ? AND expires >= ?", (code, int(time.time()))).fetchone()
    if not row:
        return None
    con.execute("DELETE FROM tg_codes WHERE code = ?", (code,))
    con.execute("UPDATE users SET tg_id = NULL, tg_name = NULL WHERE tg_id = ?", (tg_id,))  # один TG — один пользователь
    con.execute("UPDATE users SET tg_id = ?, tg_name = ? WHERE id = ?", (tg_id, tg_name, row[0]))
    return get_user_by_id(con, row[0])


def tg_user(con, tg_id: int):
    return con.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)).fetchone()


def tg_unlink(con, uid: int) -> None:
    con.execute("UPDATE users SET tg_id = NULL, tg_name = NULL WHERE id = ?", (uid,))


def tg_set_dir(con, uid: int, rel: str) -> None:
    con.execute("UPDATE users SET tg_dir = ? WHERE id = ?", (rel, uid))


def tg_set_lang(con, uid: int, lang: str) -> None:
    con.execute("UPDATE users SET tg_lang = ? WHERE id = ? AND tg_lang IS NOT ?", (lang, uid, lang))


def bot_username(con):
    return meta_get(con, "tg_bot") or os.environ.get("TG_BOT_USERNAME") or read_env().get("TG_BOT_USERNAME")


def record_login(con, uid: int, ip: str) -> None:
    now = int(time.time())
    con.execute("UPDATE users SET last_login = ?, last_ip = ? WHERE id = ?", (now, ip, uid))
    con.execute("INSERT INTO known_ips (uid, ip, last) VALUES (?, ?, ?) "
                "ON CONFLICT (uid, ip) DO UPDATE SET last = excluded.last", (uid, ip, now))
    con.execute("DELETE FROM known_ips WHERE last < ?", (now - KNOWN_IP_DAYS * 86400,))


def known_ip(con, uid: int, ip: str) -> bool:
    return con.execute("SELECT 1 FROM known_ips WHERE uid = ? AND ip = ?", (uid, ip)).fetchone() is not None


# ------------------------------------------------ вход по коду из приложения --
# TOTP (RFC 6238): приложение (Google Authenticator, Aegis, 2FAS…) и сервер знают общий ключ
# и каждые 30 секунд независимо получают из него и текущего времени один и тот же 6-значный код.

TOTP_STEP = 30
TOTP_DIGITS = 6
RECOVERY_COUNT = 10
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # без 0/o, 1/l/i — их легко спутать


def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_code(secret: str, counter: int) -> str:
    mac = hmac.new(base64.b32decode(secret), counter.to_bytes(8, "big"), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    n = int.from_bytes(mac[off:off + 4], "big") & 0x7FFFFFFF
    return str(n % 10 ** TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_match(secret: str, code: str, after=None, now=None):
    """Номер шага, которому соответствует код (±30 секунд на расхождение часов), или None.
    Шаги не новее after не принимаются — один код нельзя использовать дважды."""
    code = re.sub(r"[\s-]", "", str(code))
    if not re.fullmatch(r"\d{%d}" % TOTP_DIGITS, code):
        return None
    cur = int((time.time() if now is None else now) // TOTP_STEP)
    for c in (cur, cur - 1, cur + 1):
        if (after is None or c > after) and hmac.compare_digest(totp_code(secret, c), code):
            return c
    return None


def totp_uri(secret: str, account: str, issuer: str) -> str:
    """otpauth://-ссылка: её содержит QR-код, по ней же телефон открывает приложение."""
    issuer = issuer.replace(":", " ").strip() or "vault"
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


def recovery_norm(code: str) -> str:
    return re.sub(r"[\s-]", "", str(code)).lower()


def recovery_hash(code: str) -> str:
    return hashlib.sha256(("vault-recovery:" + recovery_norm(code)).encode()).hexdigest()


def new_recovery_codes() -> list:
    return ["-".join("".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(4)) for _ in range(2))
            for _ in range(RECOVERY_COUNT)]


def totp_on(user) -> bool:
    return bool(user["totp_secret"])


def recovery_left(user) -> int:
    try:
        return len(json.loads(user["totp_codes"] or "[]"))
    except ValueError:
        return 0


def totp_enable(con, uid: int, secret: str, counter: int) -> list:
    """Включить вход по коду. Возвращает запасные коды — показать один раз (в базе только их хеши)."""
    codes = new_recovery_codes()
    con.execute("UPDATE users SET totp_secret = ?, totp_last = ?, totp_codes = ? WHERE id = ?",
                (secret, counter, json.dumps([recovery_hash(c) for c in codes]), uid))
    return codes


def totp_new_codes(con, uid: int) -> list:
    codes = new_recovery_codes()
    con.execute("UPDATE users SET totp_codes = ? WHERE id = ? AND totp_secret IS NOT NULL",
                (json.dumps([recovery_hash(c) for c in codes]), uid))
    return codes


def totp_disable(con, uid: int) -> None:
    con.execute("UPDATE users SET totp_secret = NULL, totp_last = NULL, totp_codes = NULL WHERE id = ?", (uid,))


def totp_check(con, uid: int, code: str, recovery: bool = True):
    """Проверить код из приложения или запасной код. Возвращает "totp", "recovery" или None.
    Принятый код сразу «гасится» в базе — повторно (и параллельно) его не примут."""
    user = get_user_by_id(con, uid)
    if user is None or not totp_on(user):
        return None
    counter = totp_match(user["totp_secret"], code, after=user["totp_last"])
    if counter is not None:
        n = con.execute("UPDATE users SET totp_last = ? WHERE id = ? AND totp_last IS ?",
                        (counter, uid, user["totp_last"])).rowcount
        return "totp" if n else None
    norm = recovery_norm(code)
    if not recovery or len(norm) != 8:
        return None
    try:
        hashes = json.loads(user["totp_codes"] or "[]")
    except ValueError:
        return None
    h = recovery_hash(norm)
    if not any(hmac.compare_digest(h, x) for x in hashes):
        return None
    left = json.dumps([x for x in hashes if x != h])
    n = con.execute("UPDATE users SET totp_codes = ? WHERE id = ? AND totp_codes IS ?",
                    (left, uid, user["totp_codes"])).rowcount
    return "recovery" if n else None


# ---------------------------------------------------------------- сеансы --
# В cookie лежит случайный токен, в базе — его хеш. Выход удаляет запись, и украденная
# cookie сразу перестаёт работать. Смена пароля завершает все остальные сеансы.

SESSION_MAX_DAYS = 30   # даже активный сеанс живёт не дольше
KNOWN_IP_DAYS = 90


def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(con, uid: int, ip: str, agent: str, prev=None) -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    con.execute("INSERT INTO sessions (id, pid, uid, created, seen, ip, agent, prev) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_hash(token), secrets.token_hex(8), uid, now, now, ip, agent[:80], prev))
    return token


def get_session(con, token: str, idle_seconds: int):
    """Действующий сеанс по токену из cookie или None."""
    row = con.execute("SELECT * FROM sessions WHERE id = ?", (session_hash(token),)).fetchone()
    now = int(time.time())
    if row is None or now - row["seen"] > idle_seconds or now - row["created"] > SESSION_MAX_DAYS * 86400:
        return None
    return row


def touch_session(con, sid: str, ip: str) -> None:
    con.execute("UPDATE sessions SET seen = ?, ip = ? WHERE id = ?", (int(time.time()), ip, sid))


def list_sessions(con, uid: int):
    return con.execute("SELECT * FROM sessions WHERE uid = ? ORDER BY seen DESC", (uid,)).fetchall()


def end_session(con, sid: str) -> None:
    con.execute("DELETE FROM sessions WHERE id = ?", (sid,))


def end_sessions(con, uid: int, keep=None) -> int:
    """Завершить все сеансы пользователя (кроме keep). Возвращает, сколько завершено."""
    return con.execute("DELETE FROM sessions WHERE uid = ? AND id IS NOT ?", (uid, keep)).rowcount


def prune_sessions(con, idle_seconds: int) -> None:
    now = int(time.time())
    con.execute("DELETE FROM sessions WHERE seen < ? OR created < ?",
                (now - idle_seconds, now - SESSION_MAX_DAYS * 86400))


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


def _under(p, top: str) -> bool:
    return p is not None and (top == "" or p == top or p.startswith(top + "/"))


def share_paths_moved(con, old: str, new: str) -> None:
    """Файл/папку переименовали или переместили — ссылки и передачи едут следом."""
    for row in con.execute("SELECT token, path FROM shares").fetchall():
        p = row["path"]
        if p == old or p.startswith(old + "/"):
            con.execute("UPDATE shares SET path = ? WHERE token = ?", (new + p[len(old):], row["token"]))
    for row in con.execute("SELECT id, path FROM transfers WHERE path IS NOT NULL").fetchall():
        if _under(row["path"], old):
            con.execute("UPDATE transfers SET path = ? WHERE id = ?", (new + row["path"][len(old):], row["id"]))


def share_paths_removed(con, path: str) -> None:
    for row in con.execute("SELECT token, path FROM shares").fetchall():
        if row["path"] == path or row["path"].startswith(path + "/"):
            delete_share(con, row["token"])
    # папку передачи удалили вручную — ссылка на скачивание больше не работает
    for row in con.execute("SELECT id, path FROM transfers WHERE path IS NOT NULL").fetchall():
        if _under(row["path"], path):
            con.execute("DELETE FROM transfers WHERE id = ?", (row["id"],))


# --------------------------------------------------------------- передачи --

TRANSFER_DAYS = (1, 7, 30)


def create_transfer(con, uid: int, label: str, max_bytes, days: int, base: str):
    now = int(time.time())
    token = secrets.token_urlsafe(12)
    con.execute("INSERT INTO transfers (token, uid, label, max_bytes, days, base, created, expires) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (token, uid, label, max_bytes, days, base, now, now + days * 86400))
    return get_transfer(con, token)


def get_transfer(con, token: str):
    return con.execute("SELECT * FROM transfers WHERE token = ?", (token,)).fetchone()


def get_transfer_by_id(con, tid: int):
    return con.execute("SELECT * FROM transfers WHERE id = ?", (tid,)).fetchone()


def get_transfer_by_dl(con, dl_token: str):
    return con.execute("SELECT * FROM transfers WHERE dl_token = ?", (dl_token,)).fetchone()


def list_transfers(con):
    return con.execute("SELECT t.*, u.name AS owner FROM transfers t LEFT JOIN users u ON u.id = t.uid "
                       "ORDER BY t.created DESC").fetchall()


def delete_transfer(con, tid: int) -> None:
    con.execute("DELETE FROM transfers WHERE id = ?", (tid,))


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
            die(tr(e, "ru"))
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
        die(tr(e, "ru"))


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
    domain = domain.removeprefix("https://").removeprefix("http://").strip("/")
    https = bool(domain) and domain != ":80"

    admin = a.admin
    if admin is None:
        admin = (input("Имя администратора [admin]: ").strip() if tty else "") or "admin"
    try:
        admin = check_username(admin)
    except ValueError as e:
        die(tr(e, "ru"))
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
    key_file = ensure_key(con, st.st_uid, st.st_gid)
    con.close()
    fix_owner(files_dir(), data_dir(), db_path())

    print(f"\nГотово. Настройки: {ENV_FILE}, пользователи: {db_path()}")
    print(f"Администратор: {admin} (все права). Остальных пользователей можно создать на сайте в разделе Users.")
    if key_file:
        print(f"Файлы на диске шифруются. Ключ: {key_file}\n"
              "  ВАЖНО: сохраните копию ключа (python3 vaultctl.py key) — без него файлы не восстановить.")
    if https:
        print(f"Сайт будет доступен по адресу https://{domain}")
    else:
        print("ВНИМАНИЕ: без домена сайт работает по HTTP — пароли идут по сети открытым текстом.\n"
              "Для HTTPS привяжите домен (A-запись на IP сервера) и запустите ./install.sh ещё раз.")


def cmd_users(_a) -> None:
    con = cli_db()
    rows = list_users(con)
    print(f"{'USER':<16} {'PERMS':<6} {'HOME':<20} {'2FA':<4} {'TELEGRAM':<16} LAST LOGIN   (r скачать w загрузить d удалять s ссылки a админ)")
    for u in rows:
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(u["last_login"])) if u["last_login"] else "never"
        if u["last_ip"]:
            last += f" from {u['last_ip']}"
        tg = ("@" + u["tg_name"] if u["tg_name"] else str(u["tg_id"])) if u["tg_id"] else "-"
        print(f"{u['name']:<16} {fmt_perms(u['perms']):<6} {'/' + u['home']:<20} {'on' if totp_on(u) else '-':<4} {tg:<16} {last}")


def cmd_useradd(a) -> None:
    con = cli_db()
    try:
        name = check_username(a.name)
        perms = parse_perms(a.perms)
        home = norm_home(a.home)
    except ValueError as e:
        die(tr(e, "ru"))
    if get_user(con, name):
        die(f"пользователь «{name}» уже существует")
    try:
        user = create_user(con, name, ask_new_password(name), perms, home)
    except ValueError as e:
        die(tr(e, "ru"))
    ensure_home(home)
    fix_owner(db_path())
    print(f"Создан пользователь {user['name']}: права {fmt_perms(user['perms'])}, папка /{user['home']}")


def cmd_usermod(a) -> None:
    if a.perms is None and a.home is None:
        die("нечего менять: укажите -p ПРАВА и/или -d ПАПКА")
    con = cli_db()
    try:
        user = update_user(con, a.name, perms=a.perms, home=a.home)
    except ValueError as e:
        die(tr(e, "ru"))
    ensure_home(user["home"])
    print(f"{user['name']}: права {fmt_perms(user['perms'])}, папка /{user['home']}")


def cmd_passwd(a) -> None:
    con = cli_db()
    if not get_user(con, a.name.lower()):
        die(f"пользователя «{a.name}» нет")
    try:
        update_user(con, a.name, password=ask_new_password(a.name))
    except ValueError as e:
        die(tr(e, "ru"))
    print("Пароль изменён. Открытые сессии этого пользователя завершены.")


def cmd_userdel(a) -> None:
    con = cli_db()
    if not a.yes and not confirm(f"Удалить пользователя {a.name}? Его файлы останутся. [y/N] "):
        return
    try:
        delete_user(con, a.name)
    except ValueError as e:
        die(tr(e, "ru"))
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
        die(f"ссылки {a.token} нет")
    delete_share(con, a.token)
    print("Ссылка отключена.")


def cmd_logout(a) -> None:
    con = cli_db()
    user = get_user(con, a.name.strip().lower())
    if not user:
        die(f"нет такого пользователя: {a.name}")
    n = end_sessions(con, user["id"])
    print(f"{user['name']}: завершено сеансов на сайте: {n}")


def cmd_2fa_off(a) -> None:
    con = cli_db()
    user = get_user(con, a.name.strip().lower())
    if not user:
        die(f"нет такого пользователя: {a.name}")
    if not totp_on(user):
        print(f"{user['name']}: вход по коду из приложения и так выключен.")
        return
    totp_disable(con, user["id"])
    print(f"{user['name']}: вход по коду из приложения выключен, запасные коды больше не действуют.")
    if "a" in user["perms"]:
        print("Администратору нужно настроить его заново: сайт предложит это при следующем входе.")
    else:
        print("Включить снова: меню аккаунта на сайте → «Двухфакторный вход».")


def cmd_tglink(a) -> None:
    con = cli_db()
    user = get_user(con, a.name.lower())
    if not user:
        die(f"пользователя «{a.name}» нет")
    code = tg_new_code(con, user["id"])
    bot = bot_username(con)
    if bot:
        print(f"Откройте на телефоне (действует 10 минут):\n  https://t.me/{bot}?start={code}")
    else:
        print("Имя бота пока неизвестно (бот ещё не запускался). Отправьте боту команду:")
    print(f"  /start {code}")


def cmd_tgunlink(a) -> None:
    con = cli_db()
    user = get_user(con, a.name.lower())
    if not user:
        die(f"пользователя «{a.name}» нет")
    tg_unlink(con, user["id"])
    print(f"Telegram отвязан от {user['name']}.")


def cmd_config(a) -> None:
    """Записать настройки в .env: vaultctl.py config KEY=VALUE ... (пустое значение — удалить)."""
    updates = {}
    pairs = a.pairs
    if pairs == ["-"]:  # KEY=VALUE построчно из stdin — чтобы секреты не светились в списке процессов
        pairs = [line.rstrip("\r\n") for line in sys.stdin if line.strip()]
    for item in pairs:
        if "=" not in item:
            die(f"ожидается КЛЮЧ=ЗНАЧЕНИЕ, получено: {item}")
        key, value = item.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            die(f"недопустимый ключ: {key}")
        if any(c in value for c in "\n\r"):
            die("значение должно быть в одну строку")
        updates[key] = value if value != "" else None
    write_env(updates)


def cmd_fixperms(_a) -> None:
    ids = owner_ids()
    if ids is None:
        die("в .env нет VAULT_UID/VAULT_GID (сначала запустите ./install.sh)")
    if getattr(os, "geteuid", lambda: -1)() != 0:
        die("запустите от root: sudo python3 vaultctl.py fixperms")
    fix_owner(files_dir(), data_dir(), recursive=True)
    print(f"Владелец files/ и data/ теперь uid={ids[0]} gid={ids[1]}")


# ------------------------------------------------------------ шифрование --

def ensure_key(con, uid=None, gid=None):
    """Создать ключ шифрования, если его ещё нет и файлы им ещё не шифровались. Возвращает путь."""
    import vaultcrypt
    path = vaultcrypt.key_path()
    try:
        key = vaultcrypt.read_key(path)
    except vaultcrypt.CryptoError as e:
        print(f"ВНИМАНИЕ: {e}")
        return path
    if key is None and meta_get(con, vaultcrypt.META_KEY_ID) is None:
        key = vaultcrypt.create_key(path, uid, gid)
        meta_set(con, vaultcrypt.META_KEY_ID, vaultcrypt.key_id(key))
    return path


def crypto_ready(need_lib: bool = True):
    """Загрузить ключ (сверив с базой) для команд, которые шифруют или расшифровывают."""
    load_env_into_os()
    import vaultcrypt
    if need_lib:
        import importlib.util
        if importlib.util.find_spec("cryptography") is None:
            die("нужен пакет cryptography: apt install python3-cryptography\n"
                "  или запустите команду в контейнере: docker compose exec vault python vaultctl.py ...")
    state = vaultcrypt.setup(cli_db(), create=False)
    if state != "ok":
        die(vaultcrypt.STATE["message"] or f"ключа шифрования нет ({vaultcrypt.key_path()})")
    return vaultcrypt


def cmd_key(_a) -> None:
    load_env_into_os()
    import vaultcrypt
    path = vaultcrypt.key_path()
    try:
        key = vaultcrypt.read_key(path)
    except vaultcrypt.CryptoError as e:
        die(str(e))
    expected = meta_get(cli_db(), vaultcrypt.META_KEY_ID)
    if key is None:
        if expected:
            die(f"файла ключа {path} нет, а файлы зашифрованы ключом {expected}.\n"
                "  Положите в этот файл резервную копию ключа (те же строки, что выдавала эта команда).")
        die(f"ключа ещё нет: он появится при первом запуске сайта ({path})")
    if expected and expected != vaultcrypt.key_id(key):
        print(f"ВНИМАНИЕ: файлы были зашифрованы другим ключом ({expected}), этот — {vaultcrypt.key_id(key)}.\n")
    print(f"Ключ шифрования ({path}).\n"
          "Сохраните весь блок ниже в менеджер паролей или на флешку — не на этом же сервере.\n"
          "Без ключа зашифрованные файлы восстановить невозможно. Чтобы вернуть ключ, положите\n"
          f"эти строки в файл {path} (права 600) и перезапустите: docker compose restart\n")
    print(vaultcrypt.key_file_text(key), end="")


def _progress(path, size):
    print(f"  {path} ({human_size(size)})", flush=True)


def cmd_encrypt(a) -> None:
    vc = crypto_ready()
    print(f"Шифрую файлы в {files_dir()} ...")
    res = vc.sweep(files_dir(), min_age=0 if a.now else 60, progress=_progress)
    print(f"Зашифровано сейчас: {res['converted']}. Всего зашифрованных файлов: {res['encrypted']}, "
          f"не зашифровано: {res['plain']}.")
    for path, e in res["errors"]:
        print(f"  не удалось: {path}: {e}")
    if res["plain"] and not res["errors"] and not a.now:
        print("Файлы, которые менялись меньше минуты назад, пропущены (может, их ещё закачивают). "
              "Повторите позже или с --now.")


def cmd_decrypt_all(a) -> None:
    vc = crypto_ready()
    if vc.encrypt_new():
        die("сначала выключите шифрование, иначе сайт зашифрует файлы снова:\n"
            "  python3 vaultctl.py config VAULT_ENCRYPTION=off && docker compose up -d")
    if not a.yes and not confirm("Все файлы будут храниться на диске без шифрования. Продолжить? [y/N] "):
        return
    res = vc.sweep(files_dir(), min_age=0, encrypt=False, progress=_progress)
    print(f"Расшифровано: {res['converted']}. Осталось зашифрованных: {res['encrypted']}.")
    for path, e in res["errors"]:
        print(f"  не удалось: {path}: {e}")


def cmd_export(a) -> None:
    vc = crypto_ready()
    root = files_dir().resolve()
    src = Path(a.src)
    src = (src if src.is_absolute() else root / src).resolve()
    if src != root and root not in src.parents:
        die(f"{a.src}: путь должен быть внутри {root}")
    if not src.exists():
        die(f"{a.src}: нет такого файла или папки")
    dest = Path(a.dest)
    if src.is_file():
        out = dest / src.name if dest.is_dir() else dest
        _export_file(vc, src, out)
        print(f"Готово: {out}")
        return
    base = dest / src.name if dest.exists() else dest
    count = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        target = base / Path(dirpath).relative_to(src)
        target.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            if not name.startswith("."):
                _export_file(vc, Path(dirpath, name), target / name)
                count += 1
    print(f"Готово: {count} файлов в {base}")


def _export_file(vc, src: Path, out: Path) -> None:
    if out.exists():
        die(f"{out} уже существует")
    print(f"  {src.relative_to(files_dir().resolve())}", flush=True)
    st = src.stat()
    with vc.open_file(src) as r, open(out, "xb") as f:
        while data := r.read(1024 * 1024):
            f.write(data)
    os.utime(out, (st.st_atime, st.st_mtime))


def human_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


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

    p = sub.add_parser("logout", help="завершить все сеансы пользователя на сайте")
    p.add_argument("name")
    p.set_defaults(func=cmd_logout)
    p = sub.add_parser("2fa-off", help="отключить вход по коду из приложения (потерян телефон)")
    p.add_argument("name")
    p.set_defaults(func=cmd_2fa_off)
    p = sub.add_parser("tglink", help="ссылка для привязки Telegram-бота")
    p.add_argument("name")
    p.set_defaults(func=cmd_tglink)
    p = sub.add_parser("tgunlink", help="отвязать Telegram от пользователя")
    p.add_argument("name")
    p.set_defaults(func=cmd_tgunlink)
    p = sub.add_parser("config", help="записать настройки в .env (KEY=VALUE)")
    p.add_argument("pairs", nargs="+")
    p.set_defaults(func=cmd_config)

    sub.add_parser("fixperms", help="вернуть владельца files/ и data/").set_defaults(func=cmd_fixperms)

    sub.add_parser("key", help="ключ шифрования: показать, чтобы сохранить копию").set_defaults(func=cmd_key)
    p = sub.add_parser("encrypt", help="зашифровать файлы, которые ещё не зашифрованы")
    p.add_argument("--now", action="store_true", help="не пропускать файлы, изменённые меньше минуты назад")
    p.set_defaults(func=cmd_encrypt)
    p = sub.add_parser("export", help="расшифрованная копия файла или папки из files/")
    p.add_argument("src", help="путь внутри files/, например Документы/отчёт.pdf")
    p.add_argument("dest", help="куда положить копию")
    p.set_defaults(func=cmd_export)
    p = sub.add_parser("decrypt-all", help="снять шифрование со всех файлов (сначала VAULT_ENCRYPTION=off)")
    p.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждение")
    p.set_defaults(func=cmd_decrypt_all)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
