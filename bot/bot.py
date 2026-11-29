"""quickfiles — Telegram-бот для хранилища.

Принимает файлы, фото и видео и сохраняет их в текущую папку пользователя, показывает папки
кнопками и отдаёт файлы обратно в чат. Файлы крупнее лимита Telegram и папки выдаёт ссылкой
сайта /s/<токен> (та же система ссылок, что на сайте; срок — VAULT_LINK_HOURS).

Бот работает с той же базой пользователей и с теми же правами, что и сайт:
r — скачивание, w — загрузка и создание папок, s — ссылки, a — администратор; пользователь
видит только свою папку. Telegram-аккаунт привязывается к пользователю сайта одноразовой ссылкой: меню профиля
на сайте → «Telegram bot…» или python3 vaultctl.py tglink на сервере.
"""
import asyncio
import errno
import html
import logging
import os
import secrets
import shutil
import stat
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.filters import Command, CommandObject, CommandStart, ExceptionTypeFilter
from aiogram.types import (BotCommand, CallbackQuery, ErrorEvent, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, User)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # запуск из папки проекта: python3 bot/bot.py
import vaultctl as core  # noqa: E402

core.load_env_into_os()
os.umask(0o022)


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


FILES_DIR = core.files_dir().resolve()
DB_PATH = core.data_dir().resolve() / "vault.db"
STAGING = FILES_DIR / ".vault-uploads"          # та же папка, что у сайта (та же файловая система)
SHOW_HIDDEN = env_bool("VAULT_SHOW_HIDDEN")
MAX_UPLOAD = int(env_num("VAULT_MAX_UPLOAD_GB", 0) * 1024**3)
MIN_FREE = int(env_num("VAULT_MIN_FREE_GB", 1) * 1024**3)
LINK_TTL = int(env_num("VAULT_LINK_HOURS", 24) * 3600)

TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
LOCAL_API = env_bool("TG_LOCAL_API")            # свой сервер Bot API (контейнер tgapi): файлы до 2 ГБ
API_URL = os.environ.get("TG_API_URL", "http://tgapi:8081").rstrip("/")
TG_API_DIR = Path(os.environ.get("TG_API_DIR", "/var/lib/telegram-bot-api"))

MB = 1024 * 1024
RECV_LIMIT = 0 if LOCAL_API else 20 * MB         # сколько бот может скачать из Telegram (0 — без лимита)
SEND_LIMIT = 2000 * MB if LOCAL_API else 50 * MB  # сколько бот может отправить в Telegram
PAGE = 20                                       # кнопок с файлами на одной странице
MAX_LIST = 5000
PARALLEL = asyncio.Semaphore(3)                 # одновременных передач файлов

log = logging.getLogger("bot")
logging.basicConfig(format="%(asctime)s bot %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("aiogram.event").setLevel(logging.WARNING)  # не писать в журнал каждое сообщение

router = Router()
router.message.filter(F.chat.type == "private")          # в группах бот молчит
router.callback_query.filter(F.message.chat.type == "private")


# ---------------------------------------------------------------- ошибки --

class Denied(Exception):
    """Ошибка, текст которой показывается пользователю."""


class NotFound(Denied):
    def __init__(self, what: str = "нет такого файла или папки"):
        super().__init__(what)


def esc(text) -> str:
    return html.escape(str(text), quote=False)


# ---------------------------------------------------------------- пути --
# Те же правила, что у сайта (app.py): скрытые имена и служебная папка недоступны,
# симлинки, ведущие за пределы папки пользователя, не раскрываются.

def is_hidden(name: str) -> bool:
    return name.startswith(".") and not SHOW_HIDDEN


def inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def check_part(part: str) -> str:
    if (part in ("", ".", "..") or "/" in part or "\x00" in part or is_hidden(part)
            or part == STAGING.name or len(part.encode()) > 255):
        raise Denied(f"недопустимое имя: {part}")
    return part


def user_root(user) -> Path:
    home = user["home"]
    if not home:
        return FILES_DIR
    try:
        root = FILES_DIR.joinpath(*home.split("/")).resolve(strict=True)
    except (OSError, RuntimeError):
        raise Denied(f"ваша папка /{home} не найдена на сервере, обратитесь к администратору")
    if not inside(root, FILES_DIR) or not root.is_dir():
        raise Denied(f"ваша папка /{home} не найдена на сервере, обратитесь к администратору")
    return root


def resolve(root: Path, segs) -> Path:
    try:
        for p in segs:
            check_part(p)
        real = root.joinpath(*segs).resolve(strict=True)
    except (Denied, OSError, RuntimeError, ValueError):
        raise NotFound()
    if not inside(real, root) or inside(real, STAGING):
        raise NotFound()
    return real


def walk_path(cwd, arg: str) -> list:
    """'..', '/', '~/x', 'a/b' относительно текущей папки -> список сегментов от корня пользователя."""
    arg = (arg or "").strip()
    if arg.startswith(("~", "/")):
        segs, arg = [], arg.lstrip("~")
    else:
        segs = list(cwd)
    for part in arg.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if segs:
                segs.pop()
        else:
            segs.append(part)
    return segs


def scan(directory: Path, root: Path):
    """[(имя, это_папка, размер)] — папки первыми, потом файлы по имени."""
    items = []
    with os.scandir(directory) as it:
        for e in it:
            if is_hidden(e.name) or e.name == STAGING.name:
                continue
            try:
                if e.is_symlink() and not inside(Path(e.path).resolve(strict=True), root):
                    continue
                st = e.stat()
            except (OSError, RuntimeError):
                continue
            if stat.S_ISDIR(st.st_mode):
                items.append((e.name, True, 0))
            elif stat.S_ISREG(st.st_mode):
                items.append((e.name, False, st.st_size))
            if len(items) >= MAX_LIST:
                break
    items.sort(key=lambda x: (not x[1], x[0].casefold()))
    return items


def make_dirs(root: Path, segs) -> Path:
    """mkdir -p внутри папки пользователя."""
    p = root
    for name in segs:
        p = p / check_part(name)
        if os.path.lexists(p):
            real = p.resolve()
            if not inside(real, root) or not real.is_dir():
                raise Denied(f"«{name}» уже есть, и это не папка")
            p = real
        else:
            p.mkdir(mode=0o755)
    return p


def safe_name(name: str) -> str:
    """Имя файла из Telegram -> безопасное имя файла на диске."""
    name = "".join(ch for ch in name if ch >= " ").replace("/", "_").replace("\\", "_").strip()
    if not SHOW_HIDDEN:
        name = name.lstrip(".")
    if name in ("", ".", "..") or name == STAGING.name:
        name = "file"
    while len(name.encode()) > 255:  # длинное имя укорачиваем, сохраняя расширение
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[:-1]}.{ext}" if dot and stem and len(ext) <= 16 else name[:-1]
    return name


def free_name(parent: Path, name: str) -> Path:
    """'photo.jpg' -> 'photo (1).jpg', как на сайте."""
    i = name.find(".", 1)
    stem, ext = (name[:i], name[i:]) if i > 0 else (name, "")
    for n in range(1, 10000):
        candidate = parent / f"{stem} ({n}){ext}"
        if not os.path.lexists(candidate):
            return candidate
    raise Denied("слишком много файлов с таким именем")


def place(part: Path, parent: Path, name: str):
    """Переносит скачанный файл на место. Существующие файлы не перезаписываются: os.link
    падает, если имя занято (даже если его только что занял сайт)."""
    os.chmod(part, 0o644)
    dest, renamed = parent / name, False
    for _ in range(100):
        if os.path.lexists(dest):
            dest, renamed = free_name(parent, name), True
        try:
            os.link(part, dest)
        except FileExistsError:
            continue
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EMLINK):
                raise
            if os.path.lexists(dest):  # файловая система без жёстких ссылок
                continue
            os.replace(part, dest)
            return dest, renamed
        part.unlink()
        return dest, renamed
    raise Denied("не удалось подобрать свободное имя файла")


# ------------------------------------------------------ формат и тексты --

PERM_WORDS = {"r": "скачивание", "w": "загрузка", "d": "удаление", "s": "ссылки", "a": "администратор"}
ICONS = {
    "🖼": {"jpg", "jpeg", "png", "gif", "webp", "heic", "bmp", "svg", "tif", "tiff"},
    "🎬": {"mp4", "mkv", "mov", "avi", "webm", "m4v", "wmv", "flv"},
    "🎵": {"mp3", "flac", "ogg", "wav", "m4a", "aac", "opus"},
    "📦": {"zip", "rar", "7z", "tar", "gz", "tgz", "xz", "bz2", "zst", "apk", "iso"},
    "📕": {"pdf"},
}


def human(n) -> str:
    n = float(n or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def icon(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return next((i for i, exts in ICONS.items() if ext in exts), "📄")


def has(user, perm: str) -> bool:
    return perm in user["perms"] or "a" in user["perms"]


def can_share(user) -> bool:
    """Ссылки /s/… — как на сайте: нужны права s и r."""
    return has(user, "s") and has(user, "r")


def where(segs) -> str:
    return "/" + "/".join(segs)


def timeout_for(size) -> int:
    """Тайм-аут передачи: не меньше 2 минут, в расчёте на 256 КБ/с, не больше 3 часов."""
    return int(min(3 * 3600, max(120, (size or 0) / (256 * 1024))))


def site_hint() -> str:
    url = core.public_url()
    return f" ({url})" if url else ""


def not_linked_text() -> str:
    return ("Этот бот работает с файлами на сайте" + esc(site_hint()) + ".\n\n"
            "Чтобы подключиться, войдите на сайт, откройте меню профиля (кнопка с вашим именем справа "
            "вверху) → <b>Telegram bot…</b> → <b>Open</b>. Ссылка одноразовая, откройте её здесь, в Telegram.")


def help_text(user, cwd) -> str:
    perms = ", ".join(w for c, w in PERM_WORDS.items() if c in user["perms"])
    lines = [f"Вы — <b>{esc(user['name'])}</b> ({esc(perms)}). Текущая папка: <code>{esc(where(cwd))}</code>", ""]
    if has(user, "w"):
        lines += ["📤 <b>Загрузка:</b> пришлите файл, фото или видео — он сохранится в текущую папку. "
                  "Фото и видео лучше отправлять «как файл»: иначе Telegram их сжимает.", ""]
    lines += ["/ls — папки и файлы кнопками" + (": нажмите на файл, чтобы скачать" if has(user, "r") else ""),
              "/cd <i>папка</i> — перейти (<code>/cd ..</code> — наверх, <code>/cd /</code> — в начало)"]
    if has(user, "w"):
        lines.append("/mkdir <i>имя</i> — создать папку и перейти в неё")
    if has(user, "r"):
        lines.append("/get <i>имя</i> — скачать файл")
    if can_share(user):
        lines.append(f"/link [<i>имя</i>] — ссылка на файл или папку (архивом), действует {LINK_TTL // 3600} ч")
    lines += ["/pwd — где я · /whoami — кто я · /logout — отвязать этот Telegram", ""]
    recv = "любого размера" if not RECV_LIMIT else f"до {human(RECV_LIMIT)}"
    tail = "."
    if has(user, "r"):
        tail = ", крупнее выдаю ссылкой." if can_share(user) else ", крупнее — скачивайте на сайте."
    lines.append(f"Лимиты Telegram: принимаю файлы {recv}, отправляю до {human(SEND_LIMIT)}{tail}")
    return "\n".join(lines)


def tg_display(u: User) -> str:
    return f"@{u.username}" if u.username else (u.full_name or str(u.id))


# --------------------------------------------------------- сессия чата --

@dataclass
class Ctx:
    tg_id: int
    user: object
    root: Path
    cwd: list
    dir: Path


def db():
    return closing(core.open_db(DB_PATH))


def load(tg_id: int):
    """Привязанный пользователь и его текущая папка, или None, если Telegram не привязан."""
    with db() as con:
        user, link = core.tg_get(con, tg_id)
    if user is None:
        return None
    root = user_root(user)
    cwd = [p for p in link["cwd"].split("/") if p]
    try:
        d = resolve(root, cwd)
        if not d.is_dir():
            raise NotFound()
    except NotFound:  # папку удалили или переименовали — возвращаемся в начало
        cwd, d = [], root
        set_cwd(tg_id, cwd)
    return Ctx(tg_id, user, root, cwd, d)


def set_cwd(tg_id: int, segs) -> None:
    with db() as con:
        core.tg_set_cwd(con, tg_id, "/".join(segs))


async def need(m: Message):
    ctx = load(m.from_user.id)
    if ctx is None:
        await m.answer(not_linked_text())
    return ctx


# --------------------------------------------------------- список папки --
# В callback_data помещается только 64 байта, поэтому кнопки ссылаются на номер элемента
# в последнем показанном списке. nonce отличает актуальный список от старых сообщений.

STATE = {}  # tg_id -> {"nonce", "cwd", "items"}


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def render(ctx: Ctx, page: int = 0):
    items = scan(ctx.dir, ctx.root)
    nonce = secrets.token_hex(3)
    STATE[ctx.tg_id] = {"nonce": nonce, "cwd": list(ctx.cwd), "items": items}
    pages = max(1, (len(items) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    rows = []
    for i in range(page * PAGE, min(len(items), (page + 1) * PAGE)):
        name, is_dir, size = items[i]
        label = f"📁 {name}" if is_dir else f"{icon(name)} {name} · {human(size)}"
        rows.append([btn(label if len(label) <= 56 else label[:55] + "…", f"{nonce}:o:{i}")])
    nav = []
    if ctx.cwd:
        nav.append(btn("⬆️ Наверх", f"{nonce}:u"))
    if page > 0:
        nav.append(btn("◀️", f"{nonce}:p:{page - 1}"))
    if pages > 1:
        nav.append(btn(f"{page + 1}/{pages}", f"{nonce}:p:{page}"))
    if page < pages - 1:
        nav.append(btn("▶️", f"{nonce}:p:{page + 1}"))
    if nav:
        rows.append(nav)
    tools = [btn("🔄 Обновить", f"{nonce}:p:{page}")]
    if can_share(ctx.user) and items:
        tools.insert(0, btn("🔗 Ссылка на папку", f"{nonce}:z"))
    rows.append(tools)

    dirs = sum(1 for _n, d, _s in items if d)
    files = len(items) - dirs
    text = f"📂 <b>{esc(where(ctx.cwd))}</b>\n"
    text += f"Папок: {dirs}, файлов: {files}" if items else "Папка пуста."
    if len(items) >= MAX_LIST:
        text += f" (показаны первые {MAX_LIST})"
    if has(ctx.user, "w"):
        text += "\n📤 Присланные файлы сохранятся сюда."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def send_listing(m: Message, ctx: Ctx) -> None:
    text, kb = render(ctx)
    await m.answer(text, reply_markup=kb)


async def edit_listing(msg: Message, ctx: Ctx, page: int = 0) -> None:
    text, kb = render(ctx, page)
    try:
        await msg.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await msg.answer(text, reply_markup=kb)  # сообщение слишком старое для правки


def chdir(ctx: Ctx, segs) -> Ctx:
    d = resolve(ctx.root, segs)
    if not d.is_dir():
        raise Denied(f"{where(segs)} — это файл, а не папка")
    set_cwd(ctx.tg_id, segs)
    return Ctx(ctx.tg_id, ctx.user, ctx.root, list(segs), d)


# ------------------------------------------------------ отдача файлов --

def make_link(ctx: Ctx, path: Path) -> str:
    """Ссылка сайта /s/<токен> на файл или папку (общая система ссылок, см. app.py)."""
    base = core.public_url()
    if not base:
        raise Denied("адрес сайта не настроен (DOMAIN или VAULT_PUBLIC_URL в .env)")
    store = "" if path == FILES_DIR else str(path.relative_to(FILES_DIR))
    with db() as con:
        share = core.create_share(con, store, ctx.user["id"], int(time.time()) + LINK_TTL, None)
    return f"{base}/s/{share['token']}"


async def send_link(bot: Bot, chat_id: int, ctx: Ctx, segs, reason: str = "") -> None:
    if not has(ctx.user, "r"):
        raise Denied("у вашей учётной записи нет права на скачивание")
    path = resolve(ctx.root, segs)
    name = segs[-1] if segs else (ctx.user["home"].rsplit("/", 1)[-1] or "files")
    what = f"📁 <b>{esc(name)}</b> (архивом .zip)" if path.is_dir() else f"{icon(name)} <b>{esc(name)}</b>, {human(path.stat().st_size)}"
    if not can_share(ctx.user):  # без права s ссылку не выдаём — только подсказка про сайт
        site = core.public_url()
        await bot.send_message(chat_id, (reason + "\n" if reason else "") + f"{what}\nСкачайте на сайте"
                               + (f": {esc(site)}" if site else ".") + "\n<i>Ссылки в боте — с правом s (ссылки).</i>")
        return
    url = make_link(ctx, path)
    text = (reason + "\n" if reason else "") + f"🔗 {what}\n{esc(url)}\n<i>Ссылка действует {LINK_TTL // 3600} ч.</i>"
    log.info("link user=%s path=%s via=telegram", ctx.user["name"], where(segs))
    await bot.send_message(chat_id, text)


async def send_entry(bot: Bot, chat_id: int, ctx: Ctx, segs) -> None:
    if not has(ctx.user, "r"):
        raise Denied("у вашей учётной записи нет права на скачивание")
    path = resolve(ctx.root, segs)
    if path.is_dir():
        await send_link(bot, chat_id, ctx, segs, "Папку бот отправляет ссылкой на архив.")
        return
    size = path.stat().st_size
    if size > SEND_LIMIT:
        await send_link(bot, chat_id, ctx, segs, f"Файл больше {human(SEND_LIMIT)} — Telegram не даст его отправить.")
        return
    if size == 0:
        await send_link(bot, chat_id, ctx, segs, "Пустые файлы Telegram не принимает.")
        return
    async with PARALLEL:
        await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
        try:
            await bot.send_document(chat_id, FSInputFile(path, filename=segs[-1]),
                                    caption=f"<code>{esc(where(segs))}</code>", request_timeout=timeout_for(size))
        except (TelegramBadRequest, TelegramNetworkError, asyncio.TimeoutError) as e:
            log.warning("send failed user=%s file=%s: %s", ctx.user["name"], where(segs), e)
            await send_link(bot, chat_id, ctx, segs, "Не получилось отправить файл в Telegram, вот ссылка.")
            return
    log.info("download user=%s file=%s via=telegram", ctx.user["name"], where(segs))


# ------------------------------------------------------------- команды --

@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject) -> None:
    code = (command.args or "").strip()
    if code:
        with db() as con:
            user = core.tg_redeem_code(con, code, m.from_user.id, tg_display(m.from_user))
        if user is None:
            await m.answer("Ссылка недействительна: она одноразовая и действует 10 минут.\n"
                           "Получите новую: меню профиля на сайте → <b>Telegram bot…</b>" + esc(site_hint()) + ".")
            return
        log.info("telegram linked user=%s tg=%s (%s)", user["name"], m.from_user.id, tg_display(m.from_user))
        await m.answer(f"✓ Telegram привязан к пользователю <b>{esc(user['name'])}</b>.\n\n" + help_text(user, []))
        return
    ctx = await need(m)
    if ctx:
        await m.answer(help_text(ctx.user, ctx.cwd))


@router.message(Command("help"))
async def cmd_help(m: Message) -> None:
    ctx = await need(m)
    if ctx:
        await m.answer(help_text(ctx.user, ctx.cwd))


@router.message(Command("ls", "dir", "files"))
async def cmd_ls(m: Message, command: CommandObject) -> None:
    ctx = await need(m)
    if ctx:
        if command.args:
            ctx = chdir(ctx, walk_path(ctx.cwd, command.args))
        await send_listing(m, ctx)


@router.message(Command("cd"))
async def cmd_cd(m: Message, command: CommandObject) -> None:
    ctx = await need(m)
    if ctx:
        await send_listing(m, chdir(ctx, walk_path(ctx.cwd, command.args or "/")))


@router.message(Command("pwd"))
async def cmd_pwd(m: Message) -> None:
    ctx = await need(m)
    if ctx:
        await m.answer(f"📂 <code>{esc(where(ctx.cwd))}</code>")


@router.message(Command("whoami"))
async def cmd_whoami(m: Message) -> None:
    ctx = await need(m)
    if ctx:
        u = ctx.user
        perms = ", ".join(w for c, w in PERM_WORDS.items() if c in u["perms"])
        await m.answer(f"👤 <b>{esc(u['name'])}</b>\nПрава: {esc(perms)}\n"
                       f"Ваша папка на сервере: <code>/{esc(u['home'])}</code>\nСайт: {esc(core.public_url() or '—')}")


@router.message(Command("mkdir"))
async def cmd_mkdir(m: Message, command: CommandObject) -> None:
    ctx = await need(m)
    if not ctx:
        return
    if not has(ctx.user, "w"):
        raise Denied("у вашей учётной записи нет права создавать папки")
    if not command.args:
        await m.answer("Напишите имя папки: <code>/mkdir Фото 2026</code>")
        return
    segs = walk_path(ctx.cwd, command.args)
    if not segs:
        raise Denied("напишите имя новой папки")
    make_dirs(ctx.root, segs)
    log.info("mkdir user=%s dir=%s via=telegram", ctx.user["name"], where(segs))
    await m.answer(f"✓ Папка <code>{esc(where(segs))}</code> готова, теперь файлы сохраняются в неё.")
    await send_listing(m, chdir(ctx, segs))


@router.message(Command("get"))
async def cmd_get(m: Message, command: CommandObject) -> None:
    ctx = await need(m)
    if not ctx:
        return
    if not command.args:
        await m.answer("Напишите имя файла: <code>/get отчёт.pdf</code>, или откройте /ls и нажмите на файл.")
        return
    await send_entry(m.bot, m.chat.id, ctx, walk_path(ctx.cwd, command.args))


@router.message(Command("link"))
async def cmd_link(m: Message, command: CommandObject) -> None:
    ctx = await need(m)
    if ctx:
        if not can_share(ctx.user):
            raise Denied("для ссылок нужно право s (ссылки) — попросите администратора")
        segs = walk_path(ctx.cwd, command.args) if command.args else ctx.cwd
        await send_link(m.bot, m.chat.id, ctx, segs)


@router.message(Command("logout"))
async def cmd_logout(m: Message) -> None:
    with db() as con:
        n = core.tg_unlink(con, m.from_user.id)
    STATE.pop(m.from_user.id, None)
    if n:
        log.info("telegram unlinked tg=%s", m.from_user.id)
        await m.answer("Telegram отвязан. Подключиться снова: меню профиля на сайте → <b>Telegram bot…</b>.")
    else:
        await m.answer(not_linked_text())


# ------------------------------------------------------------- кнопки --

@router.callback_query(F.data)
async def on_button(q: CallbackQuery, bot: Bot) -> None:
    ctx = load(q.from_user.id)
    if ctx is None:
        await q.answer("Telegram не привязан к пользователю сайта", show_alert=True)
        return
    nonce, action, *rest = (q.data.split(":") + [""])[:3]
    st = STATE.get(q.from_user.id)
    if st is None or st["nonce"] != nonce:
        await q.answer("Список устарел — показываю заново")
        await edit_listing(q.message, ctx)
        return
    arg = int(rest[0]) if rest and rest[0].isdigit() else 0
    # Сначала проверки (они могут ответить ошибкой на кнопку), потом ответ на нажатие.
    if action == "o" and arg < len(st["items"]):
        name, is_dir, _size = st["items"][arg]
        segs = st["cwd"] + [name]
        if is_dir:
            new = chdir(ctx, segs)
            await q.answer()
            await edit_listing(q.message, new)
        else:
            if not has(ctx.user, "r"):
                raise Denied("у вашей учётной записи нет права на скачивание")
            await q.answer("Отправляю…")
            await send_entry(bot, q.message.chat.id, ctx, segs)
    elif action in ("u", "p"):
        new = chdir(ctx, st["cwd"][:-1] if action == "u" else st["cwd"])
        await q.answer()
        await edit_listing(q.message, new, arg if action == "p" else 0)
    elif action == "z":
        await q.answer()
        await send_link(bot, q.message.chat.id, ctx, st["cwd"])
    else:
        await q.answer()


# ----------------------------------------------------------- загрузка --

def media_info(m: Message):
    ts = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(m.date.timestamp()))
    if m.document:
        f, name = m.document, m.document.file_name or f"file_{ts}"
    elif m.photo:
        f, name = m.photo[-1], f"photo_{ts}.jpg"  # самый крупный размер
    elif m.video:
        f, name = m.video, m.video.file_name or f"video_{ts}.mp4"
    elif m.animation:
        f, name = m.animation, m.animation.file_name or f"animation_{ts}.mp4"
    elif m.audio:
        f, name = m.audio, m.audio.file_name or f"audio_{ts}.mp3"
    elif m.voice:
        f, name = m.voice, f"voice_{ts}.ogg"
    else:
        f, name = m.video_note, f"videonote_{ts}.mp4"
    return f.file_id, safe_name(name), f.file_size


@router.message(F.document | F.photo | F.video | F.animation | F.audio | F.voice | F.video_note)
async def on_file(m: Message, bot: Bot) -> None:
    ctx = await need(m)
    if not ctx:
        return
    if not has(ctx.user, "w"):
        raise Denied("у вашей учётной записи нет права загружать файлы")
    file_id, name, size = media_info(m)
    if size:
        if RECV_LIMIT and size > RECV_LIMIT:
            await m.reply(f"Файл {human(size)}: через Telegram бот может принять не больше {human(RECV_LIMIT)}.\n"
                          f"Загрузите его через сайт{esc(site_hint())} или попросите администратора включить "
                          f"большие файлы (<code>python3 vaultctl.py telegram</code>).")
            return
        if MAX_UPLOAD and size > MAX_UPLOAD:
            raise Denied(f"файл слишком большой (на сервере ограничение {human(MAX_UPLOAD)})")
        free = shutil.disk_usage(FILES_DIR).free - MIN_FREE
        if size > free:
            raise Denied(f"на сервере не хватает места (свободно {human(max(0, free))})")

    status = await m.reply(f"⏳ Сохраняю <b>{esc(name)}</b>" + (f", {human(size)}" if size else "") + "…")
    part = STAGING / f"tg-{secrets.token_hex(8)}.tgpart"  # не *.part: те принадлежат сайту
    try:
        async with PARALLEL:
            tf = await bot.get_file(file_id, request_timeout=timeout_for(size))
            await bot.download_file(tf.file_path, destination=part, timeout=timeout_for(size))
        if LOCAL_API:  # свой сервер Bot API хранит копию — она больше не нужна
            src = Path(tf.file_path)
            if inside(src.resolve(), TG_API_DIR.resolve()):
                src.unlink(missing_ok=True)
        if MAX_UPLOAD and part.stat().st_size > MAX_UPLOAD:
            raise Denied(f"файл слишком большой (на сервере ограничение {human(MAX_UPLOAD)})")
        parent = resolve(ctx.root, ctx.cwd)
        if not parent.is_dir():
            raise NotFound("папку, в которую сохранялся файл, удалили")
        dest, renamed = await asyncio.to_thread(place, part, parent, name)
    except TelegramBadRequest as e:
        log.warning("upload failed user=%s file=%s: %s", ctx.user["name"], name, e)
        text = "файл слишком большой для Telegram Bot API" if "too big" in str(e) else str(e)
        await status.edit_text(f"❌ Не сохранено: {esc(text)}")
        return
    except Denied as e:
        await status.edit_text(f"❌ Не сохранено: {esc(e)}")
        return
    except (TelegramNetworkError, asyncio.TimeoutError, OSError) as e:
        log.warning("upload failed user=%s file=%s: %r", ctx.user["name"], name, e)
        reason = "на сервере закончилось место" if getattr(e, "errno", None) == errno.ENOSPC else "ошибка связи или диска"
        await status.edit_text(f"❌ Не сохранено: {reason}. Попробуйте ещё раз.")
        return
    finally:
        part.unlink(missing_ok=True)
    rel = ctx.cwd + [dest.name]
    real_size = dest.stat().st_size
    log.info("upload user=%s file=%s size=%d via=telegram", ctx.user["name"], where(rel), real_size)
    text = f"✓ Сохранено: <code>{esc(where(rel))}</code>, {human(real_size)}"
    if renamed:
        text += f"\n(файл «{esc(name)}» уже был, новый сохранён как «{esc(dest.name)}»)"
    await status.edit_text(text)


@router.message()
async def on_other(m: Message) -> None:
    ctx = await need(m)
    if ctx:
        await m.answer("Пришлите файл, чтобы сохранить его в <code>" + esc(where(ctx.cwd)) + "</code>, "
                       "или откройте /ls. Все команды — /help.")


# ------------------------------------------------------------- ошибки --

async def on_denied(event: ErrorEvent) -> None:
    text = str(event.exception)
    u = event.update
    chat_msg = u.message
    if u.callback_query:
        try:
            await u.callback_query.answer(text[:190], show_alert=True)
            return
        except TelegramBadRequest:  # на кнопку уже ответили — пишем сообщением
            chat_msg = u.callback_query.message
    if chat_msg:
        await chat_msg.answer(f"⛔ {esc(text[:1].upper() + text[1:])}")


async def on_error(event: ErrorEvent) -> None:
    log.error("error while handling update %s", event.update.update_id, exc_info=event.exception)
    u = event.update
    try:
        if u.callback_query:
            await u.callback_query.answer("Внутренняя ошибка, попробуйте ещё раз", show_alert=True)
        elif u.message:
            await u.message.answer("❌ Внутренняя ошибка, попробуйте ещё раз.")
    except Exception:  # noqa: BLE001 — сообщить об ошибке не удалось, она уже в журнале
        pass


# --------------------------------------------------------------- запуск --

COMMANDS = [
    ("ls", "папки и файлы"), ("cd", "перейти в папку"), ("mkdir", "создать папку"),
    ("get", "скачать файл"), ("link", "временная ссылка на файл или папку"), ("pwd", "текущая папка"),
    ("whoami", "кто я"), ("help", "справка"), ("logout", "отвязать этот Telegram"),
]


def startup_checks() -> None:
    if not TOKEN:
        raise SystemExit("bot: не задан TG_BOT_TOKEN. Запустите на сервере: python3 vaultctl.py telegram")
    if not DB_PATH.exists():
        raise SystemExit(f"bot: нет базы пользователей {DB_PATH}. Запустите: python3 vaultctl.py init")
    if not FILES_DIR.is_dir() or not os.access(FILES_DIR, os.W_OK):
        raise SystemExit(f"bot: нет доступа на запись в {FILES_DIR}. Запустите: sudo python3 vaultctl.py fixperms")
    core.open_db(DB_PATH, create=True).close()  # создаёт таблицы бота в старой базе
    STAGING.mkdir(exist_ok=True)
    for f in STAGING.glob("*.tgpart"):  # недокачанное до перезапуска
        f.unlink(missing_ok=True)


async def connect(bot: Bot):
    delay = 2
    while True:
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError:
            raise SystemExit("bot: Telegram не принял токен. Проверьте его: python3 vaultctl.py telegram")
        except (TelegramNetworkError, TelegramBadRequest, OSError, asyncio.TimeoutError) as e:
            where_ = API_URL if LOCAL_API else "api.telegram.org"
            log.warning("cannot reach %s (%s), retry in %ds", where_, e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def main() -> None:
    startup_checks()
    session = (AiohttpSession(api=TelegramAPIServer.from_base(API_URL, is_local=True))
               if LOCAL_API else AiohttpSession())
    bot = Bot(TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML,
                                                                   link_preview_is_disabled=True))
    me = await connect(bot)
    expected = core.tg_bot_username()
    if expected and expected.lower() != (me.username or "").lower():
        log.warning("TG_BOT_USERNAME=%s, but the token belongs to @%s: run python3 vaultctl.py telegram",
                    expected, me.username)
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS])
    log.info("bot started: @%s, files up to %s in / %s out (%s)", me.username,
             human(RECV_LIMIT) if RECV_LIMIT else "any size", human(SEND_LIMIT),
             f"local Bot API {API_URL}" if LOCAL_API else "cloud Bot API")
    dp = Dispatcher()
    dp.errors.register(on_denied, ExceptionTypeFilter(Denied))
    dp.errors.register(on_error)
    dp.include_router(router)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
