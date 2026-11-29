"""Безопасная работа с файлами хранилища — общая для сайта (app.py) и Telegram-бота (bot.py).

Все пути приходят как строки «относительно корня пользователя» (его папки или всего files/).
Здесь блокируются: '..', скрытые файлы (имя с точки), служебная папка загрузок
и симлинки, ведущие за пределы корня. Пользоваться только этими функциями.
"""
import errno
import os
import shutil
import stat
from pathlib import Path

import vaultctl as core

SHOW_HIDDEN = (os.environ.get("VAULT_SHOW_HIDDEN") or "").strip().lower() in ("1", "true", "yes", "on")
FILES_DIR = core.files_dir().resolve()
STAGING = FILES_DIR / ".vault-uploads"   # недокачанные загрузки (та же ФС, что и файлы)
MAX_LIST = 5000                           # максимум элементов в одной папке


class HttpError(Exception):
    """Ошибка с HTTP-статусом. Сайт превращает её в JSON-ответ, бот — в сообщение."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def not_found():
    return HttpError(404, "No such file or directory")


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


def norm(rel: str) -> str:
    return "/".join(split_rel(rel))


def user_root(user) -> Path:
    """Корень, который видит пользователь: весь files/ или его папка (home)."""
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


def resolve(root: Path, rel: str) -> Path:
    """Путь -> реальный путь внутри root (симлинки раскрываются, ведущие наружу — блокируются)."""
    try:
        real = root.joinpath(*split_rel(rel)).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise not_found()
    if not inside(real, root) or inside(real, STAGING):
        raise not_found()
    return real


def resolve_entry(root: Path, rel: str) -> Path:
    """Сам элемент без раскрытия последнего симлинка — для удаления и перемещения."""
    parts = split_rel(rel)
    if not parts:
        raise HttpError(400, "refusing to modify your home folder itself")
    parent = resolve(root, "/".join(parts[:-1]))
    entry = parent / parts[-1]
    if not parent.is_dir() or not os.path.lexists(entry):
        raise not_found()
    return entry


def resolve_new(root: Path, rel: str) -> Path:
    """Путь для нового элемента: родитель должен существовать."""
    raw = [p for p in (rel or "").split("/") if p not in ("", ".")]
    if not raw:
        raise HttpError(400, "missing name")
    parent = resolve(root, "/".join(raw[:-1]))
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


def rel_to(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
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


def free_name(parent: Path, name: str) -> Path:
    """'photo.jpg' -> 'photo (1).jpg', 'backup.tar.gz' -> 'backup (1).tar.gz'."""
    if not os.path.lexists(parent / name):
        return parent / name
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


def human(n: int) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return str(n)


def human_long(n) -> str:
    """3.4 MB — для сообщений человеку."""
    if n is None:
        return "—"
    if n < 1024:
        return f"{n} B"
    v = n / 1024
    for unit in ("KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.1f} {unit}" if v < 10 else f"{v:.0f} {unit}"
        v /= 1024
    return str(n)
