"""Шифрование файлов хранилища на диске: AES-256-GCM, ключ — в файле data/vault.key.

Зачем: файлы в папке files/ лежат зашифрованными, поэтому её копия (бэкап, снимок диска,
скачанная по scp папка) без ключа бесполезна. Сайт и бот расшифровывают файлы на лету,
имена файлов и папок остаются как есть.

Формат файла (версия 1):
  "QFENC\\0\\1\\0" (8 байт) + соль (32 байта)
  + куски по 64 КБ открытого текста, каждый зашифрован AES-256-GCM (+16 байт метки).
Ключ файла = HKDF-SHA256(главный ключ, соль). Nonce куска = номер куска (11 байт) + флаг
«последний» (1 байт): куски нельзя переставить, подменить или незаметно отрезать хвост.
Куски позволяют читать файл с любого места — работают докачка и перемотка видео.

Файлы, которые положили в files/ мимо сайта (scp, rsync), сайт сам шифрует в фоне.
Управление ключом работает без сторонних библиотек (нужно vaultctl.py на хосте);
для шифрования нужен пакет cryptography (есть в Docker-образе).
"""
import base64
import hashlib
import hmac
import os
import secrets
import shutil
import stat
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import vaultctl as core

MAGIC = b"QFENC\x00\x01\x00"
SALT_LEN = 32
HEADER_LEN = len(MAGIC) + SALT_LEN       # 40
CHUNK = 64 * 1024                        # открытый текст в одном куске
TAG = 16
BLOCK = CHUNK + TAG                      # кусок на диске
KEY_LEN = 32
META_KEY_ID = "enc_key_id"               # отпечаток ключа в базе: так видно, что файл ключа подменили или потеряли
TMP_PREFIX = ".qfenc-"                   # временные файлы шифрования «на месте» (скрытые)


class CryptoError(Exception):
    """Файл не расшифровать: нет ключа, ключ не тот или файл повреждён."""


# ------------------------------------------------------------------ ключ --

def key_path() -> Path:
    return Path(os.environ.get("VAULT_KEY_FILE") or core.data_dir() / "vault.key")


def key_id(key: bytes) -> str:
    """Отпечаток ключа (не сам ключ): по нему сверяются файл ключа и база."""
    return hashlib.sha256(b"quickfiles key id\x00" + key).hexdigest()[:16]


def key_file_text(key: bytes) -> str:
    return (
        "# quickfiles encryption key. Keep a copy in a safe place: without it the files cannot be decrypted.\n"
        "# Ключ шифрования quickfiles. Храните копию в надёжном месте: без него файлы не расшифровать.\n"
        f"# id: {key_id(key)}\n"
        f"{base64.b64encode(key).decode()}\n"
    )


def parse_key(text: str) -> bytes:
    body = "".join(line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    try:
        key = base64.b64decode(body, validate=True)
    except ValueError:
        raise CryptoError("The key file is damaged") from None
    if len(key) != KEY_LEN:
        raise CryptoError("The key file is damaged")
    return key


def read_key(path: Path | None = None) -> bytes | None:
    path = path or key_path()
    try:
        return parse_key(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise CryptoError(f"Cannot read the key file {path}: {e}") from None


def create_key(path: Path | None = None, uid: int | None = None, gid: int | None = None) -> bytes:
    """Новый случайный ключ в файл с правами 600. Файл появляется целиком или никак;
    существующий не перезаписывается (FileExistsError)."""
    path = path or key_path()
    key = secrets.token_bytes(KEY_LEN)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key_file_text(key))
            f.flush()
            os.fsync(f.fileno())
        if uid is not None and gid is not None and os.geteuid() == 0:
            os.chown(tmp, uid, gid)
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return key


# Состояние ключа в этом процессе.
_key: bytes | None = None
STATE = {"state": "off", "key_id": None, "message": ""}


def setup(con, create: bool) -> str:
    """Загрузить ключ при старте. create — создать ключ, если его ещё не было (первый запуск сайта).
    Состояния: ok — ключ загружен (при VAULT_ENCRYPTION=off новые файлы не шифруются);
    off — ключа нет и создать его нельзя (хранилище только для чтения);
    missing — файлы шифровались, а файла ключа нет; mismatch — ключ не тот, что был."""
    global _key
    _key = None
    expected = core.meta_get(con, META_KEY_ID)
    path = key_path()
    try:
        if create and expected is None and path.exists() and path.stat().st_size == 0:
            path.unlink()   # пустой файл — остаток прерванного создания ключа
    except OSError:
        pass
    try:
        key = read_key()
    except CryptoError as e:
        STATE.update(state="missing", key_id=expected, message=str(e))
        return STATE["state"]
    if key is None and expected is None and create:
        try:
            key = create_key()
        except FileExistsError:   # одновременно создал другой процесс
            key = read_key()
    if key is None:
        STATE.update(state="missing" if expected else "off", key_id=expected,
                     message=f"Key file not found: {key_path()}" if expected else "")
        return STATE["state"]
    kid = key_id(key)
    if expected is None:
        core.meta_set(con, META_KEY_ID, kid)
    elif expected != kid:
        STATE.update(state="mismatch", key_id=expected,
                     message=f"The key file {key_path()} is not the key the files were encrypted with")
        return STATE["state"]
    _key = key
    disabled = (os.environ.get("VAULT_ENCRYPTION") or "").strip().lower() in ("0", "off", "no", "false")
    STATE.update(state="ok", key_id=kid, message="", encrypt_new=not disabled)
    return STATE["state"]


def load_key_only(key: bytes) -> None:
    """Для утилит: работать с уже прочитанным ключом без проверки по базе."""
    global _key
    _key = key
    STATE.update(state="ok", key_id=key_id(key), message="", encrypt_new=True)


def master_key() -> bytes:
    if _key is None:
        raise CryptoError(STATE.get("message") or "The encryption key is not loaded")
    return _key


def encrypt_new() -> bool:
    """Шифровать ли новые файлы (ключ есть и шифрование не выключено)."""
    return _key is not None and STATE.get("encrypt_new", False)


# --------------------------------------------------------------- формат --

def file_key(master: bytes, salt: bytes) -> bytes:
    """HKDF-SHA256 (RFC 5869) на 32 байта: отдельный ключ для каждого файла."""
    prk = hmac.new(salt, master, hashlib.sha256).digest()
    return hmac.new(prk, b"quickfiles file key v1\x01", hashlib.sha256).digest()


def _nonce(index: int, last: bool) -> bytes:
    return index.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def _aead(key: bytes):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise CryptoError("The Python package 'cryptography' is not installed "
                          "(Debian: apt install python3-cryptography)") from None
    return AESGCM(key)


def _invalid_tag():
    from cryptography.exceptions import InvalidTag
    return InvalidTag


def chunks_for(plain: int) -> int:
    return max(1, -(-plain // CHUNK))


def encrypted_size(plain: int) -> int:
    return HEADER_LEN + plain + chunks_for(plain) * TAG


def plain_size_of(enc: int) -> int:
    body = enc - HEADER_LEN
    if body < TAG:
        return 0
    return max(0, body - (-(-body // BLOCK)) * TAG)


def has_header(head: bytes) -> bool:
    return head[:len(MAGIC)] == MAGIC


# Кэш «зашифрован ли файл»: (устройство, inode, размер, mtime) -> (зашифрован, размер открытого текста).
# Списки папок не открывают каждый файл повторно.
_info_cache: dict = {}
_info_lock = threading.Lock()


def file_info(path: Path, st: os.stat_result | None = None) -> tuple[bool, int]:
    """(зашифрован ли, размер открытого текста). Не требует ключа."""
    if st is None:
        st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size < HEADER_LEN + TAG:
        return False, st.st_size
    k = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _info_cache.get(k)
    if hit is not None:
        return hit
    try:
        with open(path, "rb") as f:
            enc = has_header(f.read(len(MAGIC)))
    except OSError:
        return False, st.st_size
    res = (True, plain_size_of(st.st_size)) if enc else (False, st.st_size)
    with _info_lock:
        if len(_info_cache) > 200_000:
            _info_cache.clear()
        _info_cache[k] = res
    return res


def plain_size(path: Path, st: os.stat_result | None = None) -> int:
    return file_info(path, st)[1]


# --------------------------------------------------------------- чтение --

class Reader:
    """Файл хранилища для чтения: прозрачно расшифровывает зашифрованные и читает обычные как есть.
    Нет fileno() — чтобы сервер не отправил клиенту байты с диска напрямую (sendfile)."""

    def __init__(self, path: Path):
        self.f = open(path, "rb")
        try:
            head = self.f.read(HEADER_LEN)
            size = os.fstat(self.f.fileno()).st_size
            self.encrypted = len(head) == HEADER_LEN and has_header(head) and size >= HEADER_LEN + TAG
            if self.encrypted:
                self.aead = _aead(file_key(master_key(), head[len(MAGIC):]))
                self.size = plain_size_of(size)
                self.chunks = chunks_for(self.size)
            else:
                self.aead = None
                self.size = size
        except BaseException:
            self.f.close()
            raise
        self.pos = 0
        self._ci = -1
        self._cdata = b""

    def _chunk(self, i: int) -> bytes:
        if i != self._ci:
            self.f.seek(HEADER_LEN + i * BLOCK)
            block = self.f.read(BLOCK)
            try:
                self._cdata = self.aead.decrypt(_nonce(i, i == self.chunks - 1), block, None)
            except _invalid_tag():
                raise CryptoError("The file is damaged or was encrypted with another key") from None
            self._ci = i
        return self._cdata

    def read(self, n: int = -1) -> bytes:
        end = self.size if n is None or n < 0 else min(self.size, self.pos + n)
        if self.pos >= end:
            return b""
        if not self.encrypted:
            self.f.seek(self.pos)
            data = self.f.read(end - self.pos)
            self.pos += len(data)
            return data
        out = bytearray()
        while self.pos < end:
            i, off = divmod(self.pos, CHUNK)
            piece = self._chunk(i)[off:off + end - self.pos]
            if not piece:
                raise CryptoError("The file is damaged (truncated)")
            out += piece
            self.pos += len(piece)
        return bytes(out)

    def seek(self, pos: int, whence: int = 0) -> int:
        base = {0: 0, 1: self.pos, 2: self.size}[whence]
        self.pos = max(0, base + pos)
        return self.pos

    def tell(self) -> int:
        return self.pos

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def close(self) -> None:
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_file(path: Path) -> Reader:
    return Reader(path)


def iter_range(path: Path, start: int = 0, end: int | None = None, block: int = 256 * 1024):
    """Генератор открытого текста [start, end) — для ответов сервера."""
    with Reader(path) as r:
        end = r.size if end is None else min(end, r.size)
        r.seek(start)
        while r.tell() < end:
            data = r.read(min(block, end - r.tell()))
            if not data:
                break
            yield data


def read_all(path: Path, limit: int | None = None) -> bytes:
    with Reader(path) as r:
        return r.read(-1 if limit is None else limit)


# --------------------------------------------------------------- запись --

class EncWriter:
    """Пишет зашифрованный файл по частям. Состояние живёт в памяти между запросами,
    поэтому загрузку через сайт можно докачивать: rewind(offset) откатывает к любому месту."""

    def __init__(self, path: Path, master: bytes | None = None):
        self.path = path
        salt = secrets.token_bytes(SALT_LEN)
        self.aead = _aead(file_key(master or master_key(), salt))
        self.chunks = 0                 # сколько целых кусков уже на диске
        self.buf = bytearray()          # хвост: от 1 до CHUNK байт ждут, будут ли ещё данные
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(MAGIC + salt)

    @property
    def size(self) -> int:
        return self.chunks * CHUNK + len(self.buf)

    def write(self, data: bytes) -> None:
        self.buf += data
        if len(self.buf) <= CHUNK:
            return
        with open(self.path, "ab") as f:
            while len(self.buf) > CHUNK:   # последний кусок держим в памяти до finish()
                f.write(self.aead.encrypt(_nonce(self.chunks, False), bytes(self.buf[:CHUNK]), None))
                del self.buf[:CHUNK]
                self.chunks += 1

    def rewind(self, pos: int) -> None:
        if pos >= self.size:
            return
        k = pos // CHUNK
        if k < self.chunks:
            # нужное место уже зашифровано на диске: возвращаем начало того куска в буфер
            with open(self.path, "r+b") as f:
                f.seek(HEADER_LEN + k * BLOCK)
                plain = self.aead.decrypt(_nonce(k, False), f.read(BLOCK), None)
                f.truncate(HEADER_LEN + k * BLOCK)
            self.chunks = k
            self.buf = bytearray(plain[:pos - k * CHUNK])
        else:
            del self.buf[pos - self.chunks * CHUNK:]

    def finish(self, sync: bool = False) -> None:
        with open(self.path, "ab") as f:
            f.write(self.aead.encrypt(_nonce(self.chunks, True), bytes(self.buf), None))
            if sync:
                f.flush()
                os.fsync(f.fileno())
        self.chunks += 1
        self.buf = bytearray()


class PlainWriter:
    """То же без шифрования (VAULT_ENCRYPTION=off или ключа нет)."""

    def __init__(self, path: Path):
        self.path = path
        self.size = 0
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)

    def write(self, data: bytes) -> None:
        with open(self.path, "ab") as f:
            f.write(data)
        self.size += len(data)

    def rewind(self, pos: int) -> None:
        if pos < self.size:
            os.truncate(self.path, pos)
            self.size = pos

    def finish(self, sync: bool = False) -> None:
        if sync:
            with open(self.path, "ab") as f:
                os.fsync(f.fileno())


def new_writer(path: Path):
    """Писатель нового файла: зашифрованного, если шифрование включено."""
    return EncWriter(path) if encrypt_new() else PlainWriter(path)


def write_stream(src, dst: Path, writer=None) -> int:
    """Скопировать поток src в новый файл dst (зашифровав, если включено). Возвращает размер."""
    w = writer or new_writer(dst)
    while True:
        data = src.read(1024 * 1024)
        if not data:
            break
        w.write(data)
    w.finish(sync=True)
    return w.size


# ------------------------------------------------- шифрование «на месте» --

def _same(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_dev, b.st_ino, b.st_size, b.st_mtime_ns)


def _copy_attrs(st: os.stat_result, path: Path) -> None:
    os.chmod(path, stat.S_IMODE(st.st_mode))
    if os.geteuid() == 0:
        try:
            os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def convert_in_place(path: Path, encrypt: bool = True, lock=None, min_age: float = 0, min_free: int = 0) -> str:
    """Зашифровать (или расшифровать) файл, заменив его. Возвращает:
    done; skip — уже в нужном виде; busy — файл недавно менялся (может, ещё закачивается);
    changed — файл изменился во время работы; space — мало места на диске."""
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        return "skip"
    enc, _plain = file_info(path, st)
    if enc == encrypt:
        return "skip"
    if time.time() - max(st.st_mtime, st.st_ctime) < min_age:
        return "busy"
    if shutil.disk_usage(path.parent).free - st.st_size - min_free < 0:
        return "space"
    tmp = path.parent / f"{TMP_PREFIX}{secrets.token_hex(6)}.tmp"
    try:
        with Reader(path) as src:
            if not _same(os.fstat(src.f.fileno()), st):
                return "changed"
            write_stream(src, tmp, EncWriter(tmp) if encrypt else PlainWriter(tmp))
        _copy_attrs(st, tmp)
        with lock or nullcontext():
            if not _same(path.lstat(), st):
                return "changed"
            os.replace(tmp, path)
        tmp = None
        return "done"
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


# ------------------------------------------------ фоновое шифрование --
# Раз в несколько минут сайт обходит files/ и шифрует то, что положили мимо него (scp, rsync).

SWEEP = {
    "running": False, "last": None, "took": None,
    "encrypted": 0, "encrypted_bytes": 0, "plain": 0, "plain_bytes": 0,
    "converted": 0, "errors": [], "current": None,
}


def sweep(root: Path, lock=None, min_age: float = 120, min_free: int = 0, log=None, encrypt: bool = True,
          progress=None) -> dict:
    """Обойти root и привести файлы к нужному виду. Скрытые файлы и папки не трогаются."""
    stats = {"encrypted": 0, "encrypted_bytes": 0, "plain": 0, "plain_bytes": 0, "converted": 0, "errors": []}
    now = time.time()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            path = Path(dirpath, name)
            if name.startswith(TMP_PREFIX) and name.endswith(".tmp"):
                try:   # остаток прерванного шифрования
                    if now - path.lstat().st_mtime > 86400:
                        path.unlink()
                except OSError:
                    pass
                continue
            if name.startswith("."):
                continue
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                enc, size = file_info(path, st)
                if enc != encrypt:
                    if progress:
                        progress(path, size)
                    res = convert_in_place(path, encrypt, lock, min_age, min_free)
                    if res == "done":
                        stats["converted"] += 1
                        enc = encrypt
                        if log:
                            log.info("%s %s", "encrypted" if encrypt else "decrypted", path)
                    elif res == "space":
                        stats["errors"].append((str(path), "not enough free space"))
            except (OSError, CryptoError) as e:
                stats["errors"].append((str(path), str(e)))
                try:
                    enc, size = file_info(path)
                except OSError:
                    continue
            key = "encrypted" if enc else "plain"
            stats[key] += 1
            stats[key + "_bytes"] += size
    return stats


def start_sweeper(root: Path, lock=None, min_free: int = 0, interval: float = 180, log=None) -> threading.Thread:
    def loop():
        time.sleep(5)
        while True:
            if encrypt_new():
                t0 = time.time()
                SWEEP["running"] = True
                try:
                    res = sweep(root, lock, min_free=min_free, log=log,
                                progress=lambda p, n: SWEEP.update(current=str(p)))
                    SWEEP.update(res, last=int(time.time()), took=round(time.time() - t0, 1))
                    if res["errors"] and log:
                        log.warning("encryption: %d files could not be encrypted, e.g. %s: %s",
                                    len(res["errors"]), *res["errors"][0])
                except Exception:  # noqa: BLE001 — фоновая задача не должна падать насовсем
                    if log:
                        log.exception("encryption sweep failed")
                finally:
                    SWEEP.update(running=False, current=None)
            time.sleep(interval)

    t = threading.Thread(target=loop, name="encryption-sweeper", daemon=True)
    t.start()
    return t
