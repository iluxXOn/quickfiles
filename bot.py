"""Telegram-бот хранилища: загрузка файлов в хранилище и скачивание из него.

Работает с теми же файлами и пользователями, что и сайт. Чтобы пользоваться ботом,
человек привязывает Telegram на сайте (меню профиля → Telegram bot) — дальше бот
действует с его правами и видит только его папку.

Переменные окружения (.env):
  TG_BOT_TOKEN     токен от @BotFather (обязательно)
  TG_API_URL       адрес своего Bot API сервера, например http://tgapi:8081 (пусто — api.telegram.org)
  TG_LOCAL         1 — сервер запущен с --local: файлы до 2 ГБ вместо 20/50 МБ
  VAULT_PUBLIC_URL адрес сайта для ссылок, например https://files.example.com
"""
import asyncio
import html
import io
import logging
import os
import re
import secrets
import shutil
import socket
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse

import vaultctl as core

core.load_env_into_os()

import storage  # noqa: E402 — после загрузки .env
import vaultcrypt  # noqa: E402
from i18n import M, Size, norm_lang, plural, tr  # noqa: E402
from storage import FILES_DIR, STAGING, HttpError  # noqa: E402
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update  # noqa: E402
from telegram.constants import ChatAction, ChatType, ParseMode  # noqa: E402
from telegram.error import BadRequest, TelegramError  # noqa: E402
from telegram.ext import (  # noqa: E402
    ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
API_URL = os.environ.get("TG_API_URL", "").strip().rstrip("/")
LOCAL = (os.environ.get("TG_LOCAL") or "").strip() in ("1", "true", "yes")
MB = 1024 * 1024
SEND_LIMIT = (2000 if LOCAL else 50) * MB      # бот → человек (ограничение Telegram)
RECEIVE_LIMIT = (2000 if LOCAL else 20) * MB   # человек → бот
HOST = os.environ.get("VAULT_HOSTNAME", "vault")
_domain = os.environ.get("DOMAIN", "")
PUBLIC_URL = (os.environ.get("VAULT_PUBLIC_URL") or (f"https://{_domain}" if _domain and _domain != ":80" else "")).rstrip("/")
MIN_FREE = int(float(os.environ.get("VAULT_MIN_FREE_GB", "1") or 1) * 1024**3)
# общая папка со своим Bot API сервером (режим --local): через неё отдаются расшифрованные копии файлов
TGAPI_DIR = Path(os.environ.get("TG_API_DIR", "/var/lib/telegram-bot-api"))
DEFAULT_DIR = "Telegram"   # куда сохранять присланные файлы, пока пользователь не выбрал другую папку
PAGE = 8                   # строк в списке файлов


def _int_env(name):
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return None


OWNER_UID, OWNER_GID = _int_env("VAULT_UID"), _int_env("VAULT_GID")

logging.basicConfig(format="%(asctime)s bot %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # иначе в журнал попадёт URL с токеном
log = logging.getLogger("bot")
os.umask(0o022)


# ------------------------------------------------------------------ helpers --

def esc(s) -> str:
    return html.escape(str(s), quote=False)


def label(rel: str) -> str:
    return "~" + ("/" + rel if rel else "")


def join(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name


def parent(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def ru_plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    word = one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many
    return f"{n} {word}"


def can(user, perm: str) -> bool:
    return perm in user["perms"] or "a" in user["perms"]


def short(name: str, n: int = 34) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


ICONS = [
    ("🖼", "jpg jpeg png gif webp bmp heic heif tif tiff svg avif raw psd"),
    ("🎬", "mp4 mkv avi mov webm m4v wmv flv mpg mpeg"),
    ("🎵", "mp3 flac wav ogg oga m4a aac opus wma"),
    ("🗜", "zip tar gz tgz bz2 xz zst 7z rar iso img dmg deb rpm apk"),
    ("📕", "pdf"),
    ("📄", "doc docx odt rtf txt md xls xlsx ods csv ppt pptx odp epub"),
    ("💻", "sh py js ts go rs c cpp h java json yml yaml toml xml html css"),
]
EXT_ICON = {ext: ic for ic, exts in ICONS for ext in exts.split()}


def icon_for(name: str, is_dir: bool = False) -> str:
    if is_dir:
        return "📁"
    m = re.search(r"\.([^.]+)$", name)
    return EXT_ICON.get(m.group(1).lower(), "📦") if m else "📦"


def db():
    return closing(core.open_db())


def site_link(rel_dir: str = "") -> str:
    if not PUBLIC_URL:
        return ""
    return f"{PUBLIC_URL}/#/f/" + "/".join(quote(p) for p in rel_dir.split("/") if p)


def limit_text(n: int) -> str:
    return f"{n // MB} МБ" if n < 1024 * MB else f"{n / 1024 / MB:.0f} ГБ"


def safe_filename(name: str, fallback: str) -> str:
    name = re.sub(r"[/\\\x00-\x1f]", "_", (name or "").strip()) or fallback
    if name.startswith("."):
        name = "_" + name
    while len(name.encode()) > 200:  # оставить место для « (1)»
        stem, dot, ext = name.rpartition(".")
        name = (stem[:-1] + dot + ext) if dot and len(ext) < 12 and stem else name[:-1]
    return name


def chown(path: Path) -> None:
    """Бот работает от root в контейнере; файлы отдаём владельцу хранилища."""
    if OWNER_UID is not None and OWNER_GID is not None and os.geteuid() == 0:
        try:
            os.chown(path, OWNER_UID, OWNER_GID)
        except OSError:
            pass


def ensure_dir(root: Path, rel: str) -> Path:
    """mkdir -p внутри root, созданным папкам — правильный владелец."""
    p = root
    for part in [x for x in rel.split("/") if x]:
        p = p / storage.clean_name(part)
        if os.path.lexists(p):
            real = p.resolve()
            if not storage.inside(real, root) or not real.is_dir():
                raise HttpError(409, f"{part} is not a folder")
            p = real
        else:
            p.mkdir(mode=0o755)
            chown(p)
    return p


# Короткие ссылки на пути для кнопок (callback_data у Telegram — до 64 байт).
def ref(ctx: ContextTypes.DEFAULT_TYPE, rel: str) -> str:
    refs = ctx.user_data.setdefault("refs", {})
    for k, v in refs.items():
        if v == rel:
            return k
    if len(refs) > 400:
        for k in list(refs)[:200]:
            del refs[k]
    k = secrets.token_urlsafe(4)
    refs[k] = rel
    return k


def deref(ctx: ContextTypes.DEFAULT_TYPE, key: str):
    return ctx.user_data.get("refs", {}).get(key)


Btn = InlineKeyboardButton


# --------------------------------------------------------------- доступ --

def not_linked_text(tg_id: int) -> str:
    where = f"<a href=\"{esc(PUBLIC_URL)}\">{esc(PUBLIC_URL)}</a>" if PUBLIC_URL else "сайт хранилища"
    return (f"👋 Это бот файлового хранилища <b>{esc(HOST)}</b>.\n\n"
            f"Чтобы пользоваться им, привяжите аккаунт: откройте {where}, войдите и в меню профиля "
            f"(справа вверху) выберите <b>Telegram bot</b> → <b>Open Telegram</b>.\n\n"
            f"Ваш Telegram ID: <code>{tg_id}</code>")


def linked(handler):
    """Пускает только привязанных пользователей; передаёт (user, root)."""
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        if chat is None or chat.type != ChatType.PRIVATE or update.effective_user is None:
            return
        with db() as con:
            user = core.tg_user(con, update.effective_user.id)
            lang = norm_lang(update.effective_user.language_code)
            if user is not None and user["tg_lang"] != lang:
                core.tg_set_lang(con, user["id"], lang)
        if user is None:
            if update.callback_query:
                await update.callback_query.answer("Аккаунт не привязан — см. /start", show_alert=True)
            else:
                await update.effective_message.reply_text(not_linked_text(update.effective_user.id),
                                                          parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        try:
            root = storage.user_root(user)
        except HttpError as e:
            await reply(update, f"⚠️ {esc(e)}")
            return
        try:
            await handler(update, ctx, user, root)
        except HttpError as e:
            await reply(update, f"⚠️ {esc(e)}")
    return wrapper


async def reply(update: Update, text: str, markup=None, edit: bool = False):
    q = update.callback_query
    if edit and q:
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                              disable_web_page_preview=True)


# --------------------------------------------------------------- команды --

HELP = (
    "📤 <b>Загрузка:</b> просто пришлите файл, фото, видео или голосовое — оно сохранится в хранилище "
    "(сейчас в <code>{updir}</code>). Чтобы фото не сжималось, отправляйте его <i>как файл</i>.\n"
    "📂 <b>Файлы:</b> /files — папки и файлы кнопками; нажмите на файл, чтобы скачать его или поделиться.\n"
    "🔎 <b>Поиск:</b> напишите часть имени файла.\n"
    "🔗 <b>Ссылка:</b> в карточке файла — «Поделиться»: ссылку можно отправить кому угодно, вход не нужен.\n\n"
    "/files — мои файлы · /upload — куда сохранять · /me — аккаунт · /unlink — отвязать Telegram\n"
    "Лимит Telegram: прислать боту до {rx}, получить от бота до {tx}."
)


def help_text(user) -> str:
    return HELP.format(updir=esc(label(user["tg_dir"] or DEFAULT_DIR)), rx=limit_text(RECEIVE_LIMIT), tx=limit_text(SEND_LIMIT))


_link_attempts: dict = {}


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat, tg = update.effective_chat, update.effective_user
    if chat is None or chat.type != ChatType.PRIVATE or tg is None:
        return
    arg = ctx.args[0] if ctx.args else ""
    if arg.startswith("link-"):
        now = time.monotonic()
        tries = [t for t in _link_attempts.get(tg.id, []) if now - t < 600]
        if len(tries) >= 10:
            await update.message.reply_text("Слишком много попыток. Подождите 10 минут.")
            return
        _link_attempts[tg.id] = tries + [now]
        with db() as con:
            user = core.tg_use_code(con, arg, tg.id, tg.username or tg.full_name or str(tg.id))
        if user is None:
            await update.message.reply_text(
                "⛔️ Ссылка для привязки устарела или уже использована.\n"
                "Получите новую на сайте: меню профиля → Telegram bot.")
            return
        log.info("telegram linked user=%s tg_id=%s", user["name"], tg.id)
        await update.message.reply_text(
            f"✅ Telegram привязан к пользователю <b>{esc(user['name'])}</b> на <b>{esc(HOST)}</b>.\n\n" + help_text(user),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[Btn("📂 Мои файлы", callback_data="home")]]))
        return
    with db() as con:
        user = core.tg_user(con, tg.id)
    if user is None:
        await update.message.reply_text(not_linked_text(tg.id), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    await update.message.reply_text(
        f"👋 Привет, <b>{esc(user['name'])}</b>!\n\n" + help_text(user), parse_mode=ParseMode.HTML,
        disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup([[Btn("📂 Мои файлы", callback_data="home")]]))


@linked
async def cmd_help(update, ctx, user, root):
    await reply(update, help_text(user))


@linked
async def cmd_me(update, ctx, user, root):
    perms = ", ".join(n for c, n in [("r", "скачивание"), ("w", "загрузка"), ("d", "удаление"), ("s", "ссылки")] if can(user, c))
    if can(user, "a"):
        perms = "администратор (все права)"
    await reply(update,
                f"👤 <b>{esc(user['name'])}</b> на {esc(HOST)}\n"
                f"Права: {esc(perms or 'нет')}\n"
                f"Видимая папка: <code>/{esc(user['home'])}</code>\n"
                f"Файлы из Telegram сохраняются в: <code>{esc(label(user['tg_dir'] or DEFAULT_DIR))}</code>")


@linked
async def cmd_unlink(update, ctx, user, root):
    with db() as con:
        core.tg_unlink(con, user["id"])
    ctx.user_data.clear()
    log.info("telegram unlinked user=%s", user["name"])
    await reply(update, "Telegram отвязан. Чтобы снова пользоваться ботом, привяжите его на сайте.")


@linked
async def cmd_files(update, ctx, user, root):
    rel = " ".join(ctx.args).strip().strip("/") if ctx.args else ""
    if rel.startswith("~"):
        rel = rel[1:].strip("/")
    await show_folder(update, ctx, user, root, rel, 0, edit=False)


@linked
async def cmd_upload(update, ctx, user, root):
    if not can(user, "w"):
        await reply(update, "У вашего аккаунта нет права загружать файлы.")
        return
    rel = user["tg_dir"] or DEFAULT_DIR
    await reply(update,
                f"📥 Всё, что вы присылаете боту, сохраняется в <code>{esc(label(rel))}</code>.\n"
                "Чтобы выбрать другую папку, откройте её через /files и нажмите «📥 Сохранять сюда».",
                InlineKeyboardMarkup([[Btn("📂 Выбрать папку", callback_data="home")]]))


@linked
async def cmd_search(update, ctx, user, root):
    query = " ".join(ctx.args).strip() if ctx.args else ""
    if not query:
        await reply(update, "Напишите, что искать: например <code>/search отчёт</code> — или просто отправьте часть имени.")
        return
    await do_search(update, ctx, user, root, query)


@linked
async def on_text(update, ctx, user, root):
    text = (update.effective_message.text or "").strip()
    if text:
        await do_search(update, ctx, user, root, text)


async def do_search(update, ctx, user, root, query: str):
    pattern = query.casefold()
    hits = []
    for parts, info, _path, _d in storage.walk(root, root, 32):
        if pattern in info["name"].casefold():
            hits.append(("/".join(parts), info))
            if len(hits) >= 20:
                break
    if not hits:
        await reply(update, f"🔎 Ничего не найдено по запросу «{esc(query)}».")
        return
    rows = []
    for rel, info in hits:
        if info["type"] == "dir":
            rows.append([Btn(f"📁 {short(rel, 44)}", callback_data=f"ls:{ref(ctx, rel)}:0")])
        else:
            rows.append([Btn(f"{icon_for(info['name'])} {short(rel, 36)} · {storage.human_long(info['size'])}",
                             callback_data=f"f:{ref(ctx, rel)}")])
    more = " (показаны первые 20)" if len(hits) >= 20 else ""
    await reply(update, f"🔎 Найдено по «{esc(query)}»{more}:", InlineKeyboardMarkup(rows))


# ------------------------------------------------------------ навигация --

async def show_folder(update, ctx, user, root, rel: str, page: int = 0, edit: bool = True):
    note = ""
    try:
        target = storage.resolve(root, rel)
        if not target.is_dir():
            await show_file(update, ctx, user, root, rel, edit=edit)
            return
    except HttpError:
        note, rel, target = "⚠️ Папка не найдена — показываю корень.\n\n", "", root
    items = [info for info, _p, _l in storage.scan_dir(target, root)]
    dirs = sum(1 for i in items if i["type"] == "dir")
    files = len(items) - dirs
    pages = max(1, -(-len(items) // PAGE))
    page = min(max(0, page), pages - 1)
    rows = []
    for info in items[page * PAGE:(page + 1) * PAGE]:
        child = join(rel, info["name"])
        if info["type"] == "dir":
            rows.append([Btn(f"📁 {short(info['name'])}", callback_data=f"ls:{ref(ctx, child)}:0")])
        else:
            rows.append([Btn(f"{icon_for(info['name'])} {short(info['name'], 30)} · {storage.human_long(info['size'])}",
                             callback_data=f"f:{ref(ctx, child)}")])
    me = ref(ctx, rel)
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(Btn("◀️", callback_data=f"ls:{me}:{page - 1}"))
        nav.append(Btn(f"{page + 1} / {pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(Btn("▶️", callback_data=f"ls:{me}:{page + 1}"))
        rows.append(nav)
    updir = user["tg_dir"] or DEFAULT_DIR
    actions = []
    if rel:
        actions.append(Btn("⬆️ Наверх", callback_data=f"ls:{ref(ctx, parent(rel))}:0"))
    if can(user, "w") and updir != rel:
        actions.append(Btn("📥 Сохранять сюда", callback_data=f"here:{me}"))
    if rel and can(user, "s") and can(user, "r"):
        actions.append(Btn("🔗 Папка", callback_data=f"sh:{me}"))
    if actions:
        rows.append(actions)
    text = f"{note}📂 <b>{esc(label(rel))}</b>\n"
    text += (f"{ru_plural(dirs, 'папка', 'папки', 'папок')}, {ru_plural(files, 'файл', 'файла', 'файлов')}"
             if items else "Папка пуста.")
    if can(user, "w") and updir == rel:
        text += "\n📥 Сюда сохраняется всё, что вы присылаете боту."
    await reply(update, text, InlineKeyboardMarkup(rows) if rows else None, edit=edit)


async def show_file(update, ctx, user, root, rel: str, edit: bool = True, note: str = ""):
    path = storage.resolve(root, rel)
    if path.is_dir():
        await show_folder(update, ctx, user, root, rel, 0, edit)
        return
    st = path.stat()
    size = vaultcrypt.plain_size(path, st)
    name = rel.rsplit("/", 1)[-1]
    me = ref(ctx, rel)
    rows = []
    if can(user, "r"):
        too_big = size > SEND_LIMIT
        rows.append([Btn("⬇️ Скачать" + (" (ссылкой)" if too_big else ""), callback_data=f"get:{me}")])
    if can(user, "s") and can(user, "r"):
        rows.append([Btn("🔗 Поделиться ссылкой", callback_data=f"sh:{me}")])
    if can(user, "d"):
        rows.append([Btn("🗑 Удалить", callback_data=f"rm:{me}")])
    rows.append([Btn("« Назад", callback_data=f"ls:{ref(ctx, parent(rel))}:0")])
    date = datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%Y %H:%M")
    text = (f"{note}{icon_for(name)} <b>{esc(name)}</b>\n"
            f"{storage.human_long(size)} · {date}\n"
            f"📂 <code>{esc(label(parent(rel)))}</code>")
    await reply(update, text, InlineKeyboardMarkup(rows), edit=edit)


# ----------------------------------------------------------- скачивание --

SHARE_PRESETS = {
    "d1": (86400, None, "действует 1 день"),
    "d7": (7 * 86400, None, "действует 7 дней"),
    "d30": (30 * 86400, None, "действует 30 дней"),
    "once": (7 * 86400, 1, "одноразовая, действует 7 дней"),
    "inf": (None, None, "бессрочная"),
}


def make_share(user, root, rel: str, preset: str):
    if not (can(user, "s") and can(user, "r")):
        raise HttpError(403, "У вашего аккаунта нет права делиться ссылками")
    path = storage.resolve(root, rel)
    expires_in, max_dl, desc = SHARE_PRESETS[preset]
    store = str(path.relative_to(FILES_DIR)) if path != FILES_DIR else ""
    with db() as con:
        share = core.create_share(con, store, user["id"], int(time.time()) + expires_in if expires_in else None, max_dl)
    url = f"{PUBLIC_URL}/s/{share['token']}" if PUBLIC_URL else f"/s/{share['token']}"
    log.info("share create (telegram) user=%s path=/%s preset=%s", user["name"], store, preset)
    return url, desc


async def send_file(update, ctx, user, root, rel: str):
    q = update.callback_query
    if not can(user, "r"):
        await q.answer("Нет права скачивания", show_alert=True)
        return
    path = storage.resolve(root, rel)
    name = rel.rsplit("/", 1)[-1]
    if path.is_dir():
        await q.answer()
        await show_folder(update, ctx, user, root, rel, 0)
        return
    encrypted, size = vaultcrypt.file_info(path)
    if encrypted:
        ensure_key()
    if size > SEND_LIMIT:
        await q.answer()
        if can(user, "s"):
            url, _ = make_share(user, root, rel, "d1")
            await reply(update, f"📦 <b>{esc(name)}</b> ({storage.human_long(size)}) больше лимита Telegram "
                                f"({limit_text(SEND_LIMIT)}).\n\nСкачайте по ссылке (действует 1 день):\n{esc(url)}")
        else:
            link = site_link(parent(rel))
            await reply(update, f"📦 <b>{esc(name)}</b> больше лимита Telegram ({limit_text(SEND_LIMIT)}). "
                                + (f"Скачайте его на сайте: {esc(link)}" if link else "Скачайте его на сайте."))
        return
    await q.answer("Отправляю…")
    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
    tmp_dir = None
    try:
        if not encrypted:
            # в режиме --local библиотека передаёт серверу путь file:///files/..., и он читает файл с диска сам
            document = path
        elif LOCAL:
            # файл на диске зашифрован: Bot API серверу отдаём расшифрованную копию и сразу её удаляем
            tmp_dir = TGAPI_DIR / "vault-send" / secrets.token_hex(8)
            tmp_dir.mkdir(parents=True, mode=0o755)
            document = tmp_dir / safe_filename(name, "file")
            await asyncio.to_thread(decrypt_copy, path, document)
        else:
            document = await asyncio.to_thread(vaultcrypt.read_all, path)   # до 50 МБ — в памяти
        await ctx.bot.send_document(
            update.effective_chat.id, document=document, filename=name,
            caption=f"{icon_for(name)} {esc(label(rel))}", parse_mode=ParseMode.HTML,
            read_timeout=3600, write_timeout=3600, connect_timeout=30)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    log.info("download (telegram) user=%s file=%s size=%d", user["name"], rel, size)


def ensure_key() -> None:
    """Ключ мог появиться после запуска бота (его создаёт сайт) — перечитать."""
    if vaultcrypt.STATE["state"] != "ok":
        with db() as con:
            vaultcrypt.setup(con, create=False)


def decrypt_copy(src: Path, dst: Path) -> None:
    with vaultcrypt.open_file(src) as r, open(dst, "wb") as out:
        os.chmod(dst, 0o644)   # Bot API сервер работает под своим пользователем
        shutil.copyfileobj(r, out, 1024 * 1024)


async def share_menu(update, ctx, user, root, rel: str):
    me = ref(ctx, rel)
    name = rel.rsplit("/", 1)[-1] or HOST
    back = f"f:{me}" if not storage.resolve(root, rel).is_dir() else f"ls:{me}:0"
    rows = [
        [Btn("1 день", callback_data=f"mk:{me}:d1"), Btn("7 дней", callback_data=f"mk:{me}:d7"),
         Btn("30 дней", callback_data=f"mk:{me}:d30")],
        [Btn("Одноразовая", callback_data=f"mk:{me}:once"), Btn("Бессрочная", callback_data=f"mk:{me}:inf")],
        [Btn("« Назад", callback_data=back)],
    ]
    await reply(update, f"🔗 Ссылка на <b>{esc(name)}</b>\nПо ней можно скачать без входа на сайт. "
                        "Сколько она должна действовать?", InlineKeyboardMarkup(rows), edit=True)


# ------------------------------------------------------------ удаление --

async def ask_delete(update, ctx, user, root, rel: str):
    if not can(user, "d"):
        await update.callback_query.answer("Нет права удаления", show_alert=True)
        return
    entry = storage.resolve_entry(root, rel)
    me = ref(ctx, rel)
    what = "папку со всем содержимым" if entry.is_dir() and not entry.is_symlink() else "файл"
    await reply(update, f"🗑 Удалить {what} <b>{esc(rel.rsplit('/', 1)[-1])}</b>?\nЭто действие нельзя отменить.",
                InlineKeyboardMarkup([[Btn("Да, удалить", callback_data=f"rmy:{me}"),
                                       Btn("Отмена", callback_data=f"f:{me}")]]), edit=True)


async def do_delete(update, ctx, user, root, rel: str):
    if not can(user, "d"):
        return
    entry = storage.resolve_entry(root, rel)
    store = storage.storage_rel(entry)
    if entry.is_dir() and not entry.is_symlink():
        await asyncio.to_thread(shutil.rmtree, entry)
    else:
        entry.unlink()
    with db() as con:
        core.share_paths_removed(con, store)
    log.info("rm (telegram) user=%s path=%s", user["name"], rel)
    await update.callback_query.answer("Удалено")
    await show_folder(update, ctx, user, root, parent(rel), 0)


# ------------------------------------------------------------ загрузка --

def save_from(src: Path, part: Path) -> None:
    with open(src, "rb") as f:
        vaultcrypt.write_stream(f, part)


def pick_attachment(msg):
    stamp = (msg.date or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
    if msg.document:
        return msg.document, msg.document.file_name or f"file_{stamp}"
    if msg.photo:
        return msg.photo[-1], f"photo_{stamp}.jpg"
    if msg.video:
        return msg.video, msg.video.file_name or f"video_{stamp}.mp4"
    if msg.audio:
        a = msg.audio
        guess = " - ".join(x for x in (a.performer, a.title) if x)
        return a, a.file_name or (f"{guess}.mp3" if guess else f"audio_{stamp}.mp3")
    if msg.voice:
        return msg.voice, f"voice_{stamp}.ogg"
    if msg.video_note:
        return msg.video_note, f"video_note_{stamp}.mp4"
    if msg.animation:
        return msg.animation, msg.animation.file_name or f"animation_{stamp}.mp4"
    return None, None


@linked
async def on_file(update, ctx, user, root):
    msg = update.effective_message
    if not can(user, "w"):
        await msg.reply_text("У вашего аккаунта нет права загружать файлы.")
        return
    att, raw_name = pick_attachment(msg)
    if att is None:
        return
    name = safe_filename(raw_name, "file")
    size = att.file_size or 0
    if size > RECEIVE_LIMIT:
        link = site_link(user["tg_dir"] or DEFAULT_DIR)
        await msg.reply_text(
            f"📦 Файл больше {limit_text(RECEIVE_LIMIT)} — Telegram не даёт ботам скачивать такие файлы.\n"
            + (f"Загрузите его через сайт: {link}" if link else "Загрузите его через сайт."),
            disable_web_page_preview=True)
        return
    free = shutil.disk_usage(FILES_DIR).free
    if size > free - MIN_FREE:
        await msg.reply_text(f"💾 На сервере не хватает места (свободно {storage.human_long(max(0, free - MIN_FREE))}).")
        return
    dest_rel = user["tg_dir"] or DEFAULT_DIR
    try:
        dest = ensure_dir(root, dest_rel)
    except HttpError:
        dest_rel, dest = "", root
    ensure_key()
    status = await msg.reply_text(f"⏳ Получаю <b>{esc(name)}</b> ({storage.human_long(size)})…",
                                  parse_mode=ParseMode.HTML, reply_to_message_id=msg.message_id)
    STAGING.mkdir(exist_ok=True)
    part = STAGING / f"tg-{secrets.token_hex(8)}.tgpart"
    try:
        tg_file = await ctx.bot.get_file(att.file_id, read_timeout=3600)
        src = Path(tg_file.file_path or "")
        if LOCAL and src.is_absolute():
            # свой Bot API сервер уже скачал файл в общую папку — забираем (шифруя) и удаляем его копию
            await asyncio.to_thread(save_from, src, part)
            try:
                src.unlink()
            except OSError:
                pass
        else:
            # до 20 МБ: скачиваем в память и сразу пишем зашифрованным — открытый текст на диск не попадает
            data = await tg_file.download_as_bytearray(read_timeout=600)
            await asyncio.to_thread(vaultcrypt.write_stream, io.BytesIO(data), part)
        final = storage.free_name(dest, name)
        storage.move_into_place(part, final)
        os.chmod(final, 0o644)
        chown(final)
    except (TelegramError, OSError, HttpError, vaultcrypt.CryptoError) as e:
        part.unlink(missing_ok=True)
        log.warning("upload (telegram) failed user=%s file=%s: %s", user["name"], name, e)
        await status.edit_text(f"❌ Не удалось сохранить {esc(name)}: {esc(e)}", parse_mode=ParseMode.HTML)
        return
    rel = join(dest_rel, final.name)
    saved = vaultcrypt.plain_size(final)
    log.info("upload (telegram) user=%s file=%s size=%d", user["name"], rel, saved)
    rows = [[Btn("📂 Открыть папку", callback_data=f"ls:{ref(ctx, dest_rel)}:0")]]
    if can(user, "s") and can(user, "r"):
        rows[0].insert(0, Btn("🔗 Ссылка", callback_data=f"sh:{ref(ctx, rel)}"))
    renamed = f"\n(имя было занято — сохранено как «{esc(final.name)}»)" if final.name != name else ""
    await status.edit_text(f"✅ Сохранено: <code>{esc(label(rel))}</code> · {storage.human_long(saved)}{renamed}",
                           parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


# ------------------------------------------------------------- кнопки --

@linked
async def on_callback(update, ctx, user, root):
    q = update.callback_query
    data = q.data or ""
    if data == "noop":
        await q.answer()
        return
    if data == "home":
        await q.answer()
        await show_folder(update, ctx, user, root, "", 0, edit=False)
        return
    kind, _, rest = data.partition(":")
    key, _, arg = rest.partition(":")
    if kind == "tr":
        await open_transfer(update, ctx, user, root, key)
        return
    rel = deref(ctx, key)
    if rel is None:
        await q.answer("Меню устарело — откройте /files заново", show_alert=True)
        return
    try:
        if kind == "ls":
            await q.answer()
            await show_folder(update, ctx, user, root, rel, int(arg or 0))
        elif kind == "f":
            await q.answer()
            await show_file(update, ctx, user, root, rel)
        elif kind == "get":
            await send_file(update, ctx, user, root, rel)
        elif kind == "sh":
            if not (can(user, "s") and can(user, "r")):
                await q.answer("Нет права делиться ссылками", show_alert=True)
                return
            await q.answer()
            await share_menu(update, ctx, user, root, rel)
        elif kind == "mk" and arg in SHARE_PRESETS:
            url, desc = make_share(user, root, rel, arg)
            await q.answer("Ссылка создана")
            name = rel.rsplit("/", 1)[-1] or HOST
            await q.message.reply_text(
                f"🔗 <b>{esc(name)}</b> — {desc}. Откройте или перешлите ссылку — скачивание начнётся без входа:\n{esc(url)}",
                parse_mode=ParseMode.HTML)
        elif kind == "rm":
            await q.answer()
            await ask_delete(update, ctx, user, root, rel)
        elif kind == "rmy":
            await do_delete(update, ctx, user, root, rel)
        elif kind == "here":
            if not can(user, "w"):
                await q.answer("Нет права загрузки", show_alert=True)
                return
            storage.resolve(root, rel)
            with db() as con:
                core.tg_set_dir(con, user["id"], rel)
            user = dict(user) | {"tg_dir": rel}
            await q.answer(f"📥 Теперь файлы сохраняются в {label(rel)}", show_alert=True)
            await show_folder(update, ctx, user, root, rel, 0)
        else:
            await q.answer()
    except HttpError as e:
        await q.answer(f"⚠️ {e}", show_alert=True)


# ------------------------------------------------------------ передачи --
# Сайт помечает готовые передачи (notified = 0), бот сообщает о них администратору.

async def open_transfer(update, ctx, user, root, key: str):
    q = update.callback_query
    with db() as con:
        t = core.get_transfer_by_id(con, int(key)) if key.isdigit() else None
    folder = FILES_DIR.joinpath(*t["path"].split("/")) if t and t["path"] else None
    if t is None or folder is None or not can(user, "a") or not storage.inside(folder, root) or not folder.is_dir():
        await q.answer(tr("The transfer has already been deleted", norm_lang(update.effective_user.language_code)), show_alert=True)
        return
    await q.answer()
    await show_folder(update, ctx, user, root, storage.rel_to(folder, root), 0, edit=False)


async def notify_transfers(bot) -> None:
    with db() as con:
        rows = con.execute("SELECT t.*, u.tg_id, u.tg_lang FROM transfers t JOIN users u ON u.id = t.uid "
                           "WHERE t.state = 'done' AND t.notified = 0").fetchall()
        for r in rows:
            con.execute("UPDATE transfers SET notified = 1 WHERE id = ?", (r["id"],))
    for r in rows:
        if not r["tg_id"]:
            continue
        lang = r["tg_lang"] or "en"
        got = (plural(r["files"], "file", lang), Size(r["bytes"]))
        text = tr(M("📨 Transfer <b>{0}</b>: received {1}, {2}.", esc(r["label"]), *got) if r["label"]
                  else M("📨 Transfer #{0}: received {1}, {2}.", r["id"], *got), lang)
        rows_kb = [[Btn(tr("📂 Open folder", lang), callback_data=f"tr:{r['id']}")]]
        if PUBLIC_URL and r["dl_token"]:
            url = f"{PUBLIC_URL}/t/{r['dl_token']}"
            text += "\n" + tr(M("Download link: {0}", esc(url)), lang)
            rows_kb.append([Btn(tr("🔗 Download page", lang), url=url)])
        try:
            await bot.send_message(r["tg_id"], text, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                   reply_markup=InlineKeyboardMarkup(rows_kb))
            log.info("transfer notify id=%s tg_id=%s", r["id"], r["tg_id"])
        except TelegramError as e:
            log.warning("transfer notify id=%s failed: %s", r["id"], e)


async def notify_loop(app) -> None:
    while True:
        await asyncio.sleep(5)
        try:
            await notify_transfers(app.bot)
        except Exception:  # noqa: BLE001 — уведомления не должны останавливать бота
            log.exception("transfer notifications failed")


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("error while handling an update: %s", ctx.error, exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(f"⚠️ Ошибка: {ctx.error}")
        except TelegramError:
            pass


# --------------------------------------------------------------- запуск --

async def post_init(app):
    me = app.bot
    with db() as con:
        core.meta_set(con, "tg_bot", me.username)   # сайт покажет ссылку на бота
    await me.set_my_commands([
        BotCommand("files", "Мои файлы"),
        BotCommand("upload", "Куда сохранять присланные файлы"),
        BotCommand("search", "Найти файл"),
        BotCommand("me", "Мой аккаунт"),
        BotCommand("help", "Как пользоваться"),
        BotCommand("unlink", "Отвязать Telegram"),
    ])
    app.create_task(notify_loop(app), name="transfer-notifications")
    log.info("bot @%s started (%s mode, receive up to %s, send up to %s)", me.username,
             "local Bot API server" if LOCAL else "api.telegram.org", limit_text(RECEIVE_LIMIT), limit_text(SEND_LIMIT))


def wait_for_api(url: str, timeout: int = 90) -> None:
    """Свой Bot API сервер стартует не мгновенно — подождём, пока откроется порт."""
    u = urlparse(url)
    deadline = time.time() + timeout
    while True:
        try:
            with socket.create_connection((u.hostname, u.port or 80), timeout=3):
                return
        except OSError:
            if time.time() > deadline:
                sys.exit(f"bot: Bot API server {url} is not reachable")
            time.sleep(2)


def main() -> None:
    if not TOKEN:
        sys.exit("bot: TG_BOT_TOKEN is not set. Run ./install.sh (Telegram step) or add it to .env")
    with closing(core.open_db(create=True)) as con:   # создать/обновить таблицы
        state = vaultcrypt.setup(con, create=False)     # ключ создаёт сайт при первом запуске
    if state not in ("ok", "off"):
        log.error("encryption: %s — encrypted files cannot be sent", vaultcrypt.STATE["message"])
    builder = (ApplicationBuilder().token(TOKEN).post_init(post_init).concurrent_updates(8)
               .connect_timeout(20).read_timeout(60).write_timeout(60))
    if API_URL:
        wait_for_api(API_URL)
        builder = builder.base_url(f"{API_URL}/bot").base_file_url(f"{API_URL}/file/bot").local_mode(LOCAL)
    app = builder.build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler(["files", "ls"], cmd_files, filters=private))
    app.add_handler(CommandHandler(["upload", "folder"], cmd_upload, filters=private))
    app.add_handler(CommandHandler("search", cmd_search, filters=private))
    app.add_handler(CommandHandler(["me", "whoami"], cmd_me, filters=private))
    app.add_handler(CommandHandler("unlink", cmd_unlink, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    media = (filters.Document.ALL | filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE
             | filters.VIDEO_NOTE | filters.ANIMATION)
    app.add_handler(MessageHandler(private & media, on_file))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
