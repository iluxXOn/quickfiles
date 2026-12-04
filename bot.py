"""Telegram-бот хранилища: загрузка файлов в хранилище и скачивание из него.

Работает с теми же файлами и пользователями, что и сайт. Чтобы пользоваться ботом,
человек привязывает Telegram на сайте (меню аккаунта → Telegram-бот) — дальше бот
действует с его правами и видит только его папку.

Бот отвечает по-английски или по-русски — по языку Telegram у пользователя. В коде тексты
английские, русский перевод — в i18n.py. Фото и видео бот присылает сразу картинкой
и роликом; в папке есть кнопка «Фото и видео» — показать их альбомами по 10.
Администратор создаёт передачи (/transfer) и управляет ими (/transfers), как на сайте.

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
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import vaultctl as core

core.load_env_into_os()

import storage  # noqa: E402 — после загрузки .env
import vaultcrypt  # noqa: E402
from i18n import UNITS, M, Size, human_size, norm_lang, plural, tr  # noqa: E402
from storage import FILES_DIR, STAGING, HttpError  # noqa: E402
from telegram import (  # noqa: E402
    BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
    InputMediaVideo, Update,
)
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
PHOTO_LIMIT = 10 * MB                          # фото больше этого Telegram картинкой не примет — тогда файлом
ALBUM_BYTES = (500 if LOCAL else 50) * MB      # сколько отправлять одним альбомом (без --local — через память)
HOST = os.environ.get("VAULT_HOSTNAME", "vault")
_domain = os.environ.get("DOMAIN", "")
PUBLIC_URL = (os.environ.get("VAULT_PUBLIC_URL") or (f"https://{_domain}" if _domain and _domain != ":80" else "")).rstrip("/")
MIN_FREE = int(float(os.environ.get("VAULT_MIN_FREE_GB", "1") or 1) * 1024**3)
# общая папка со своим Bot API сервером (режим --local): через неё отдаются расшифрованные копии файлов
TGAPI_DIR = Path(os.environ.get("TG_API_DIR", "/var/lib/telegram-bot-api"))
DEFAULT_DIR = "Telegram"   # куда сохранять присланные файлы, пока пользователь не выбрал другую папку
PAGE = 8                   # строк в списке файлов и передач
TRANSFER_SIZES_GB = (1, 5, 20)   # как на сайте
TRANSFER_STALE = 3600            # как на сайте: отправитель пропал больше часа назад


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

def T(lang: str, text: str, *args) -> str:
    """Текст на языке пользователя: T(lang, "Saved: {0}", name). Аргументы — уже готовый HTML."""
    return tr(M(text, *args), lang) if args else tr(text, lang)


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def label(rel: str) -> str:
    return "~" + ("/" + rel if rel else "")


def join(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name


def parent(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def can(user, perm: str) -> bool:
    return perm in user["perms"] or "a" in user["perms"]


def is_admin(user) -> bool:
    return "a" in user["perms"]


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


def ext_of(name: str) -> str:
    m = re.search(r"\.([^.]+)$", name)
    return m.group(1).lower() if m else ""


def icon_for(name: str, is_dir: bool = False) -> str:
    if is_dir:
        return "📁"
    return EXT_ICON.get(ext_of(name), "📦")


def db():
    return closing(core.open_db())


def site_link(rel_dir: str = "") -> str:
    if not PUBLIC_URL:
        return ""
    return f"{PUBLIC_URL}/#/f/" + "/".join(quote(p) for p in rel_dir.split("/") if p)


def limit_text(n: int, lang: str) -> str:
    units = UNITS[lang]
    return f"{n // MB} {units[2]}" if n < 1024 * MB else f"{n / 1024 / MB:.0f} {units[3]}"


def fmt_time(ts, lang: str) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M" if lang == "ru" else "%Y-%m-%d %H:%M")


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
                raise HttpError(409, M("“{0}” already exists and is not a folder", part))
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


def share_button(text: str, url: str, note: str = ""):
    """Кнопка «переслать ссылку»: Telegram откроет выбор чата. Нужен полный адрес сайта."""
    if not url.startswith("http"):
        return None
    return Btn(text, url="https://t.me/share/url?" + urlencode({"url": url, "text": note}))


# --------------------------------------------------------------- доступ --

def not_linked_text(tg_id: int, lang: str) -> str:
    where = f"<a href=\"{esc(PUBLIC_URL)}\">{esc(PUBLIC_URL)}</a>" if PUBLIC_URL else T(lang, "the vault website")
    return T(lang, "👋 This is the bot of the <b>{0}</b> file vault.\n\nTo use it, link your account: open {1}, "
                   "sign in and in the account menu (top right) choose <b>Telegram bot</b> → <b>Open Telegram</b>.\n\n"
                   "Your Telegram ID: <code>{2}</code>", esc(HOST), where, tg_id)


def commands(lang: str, admin: bool = False) -> list:
    items = [("files", "My files"), ("upload", "Where the files you send are saved"), ("search", "Find a file")]
    if admin:
        items += [("transfer", "New transfer: a link for sending you files"), ("transfers", "Transfers")]
    items += [("me", "My account"), ("help", "How to use the bot"), ("unlink", "Unlink Telegram")]
    return [BotCommand(c, T(lang, d)) for c, d in items]


async def sync_commands(bot, data: dict, tg_id: int, user) -> None:
    """Команды передач в меню видны только администраторам: у их чатов своё меню."""
    want = (True, user["lang"]) if user is not None and is_admin(user) else (False,)
    cache = data.setdefault("cmds", {})
    if cache.get(tg_id) == want:
        return
    cache[tg_id] = want
    try:
        if want[0]:
            await bot.set_my_commands(commands(want[1], admin=True), scope=BotCommandScopeChat(tg_id))
        else:
            await bot.delete_my_commands(scope=BotCommandScopeChat(tg_id))
    except TelegramError as e:
        log.warning("commands for chat %s: %s", tg_id, e)


def linked(handler):
    """Пускает только привязанных пользователей; передаёт (user, root). user["lang"] — язык ответа."""
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        chat, tg = update.effective_chat, update.effective_user
        if chat is None or chat.type != ChatType.PRIVATE or tg is None:
            return
        lang = norm_lang(tg.language_code)
        with db() as con:
            row = core.tg_user(con, tg.id)
            if row is not None and row["tg_lang"] != lang:
                core.tg_set_lang(con, row["id"], lang)
        if row is None:
            if update.callback_query:
                await update.callback_query.answer(T(lang, "The account is not linked, see /start"), show_alert=True)
            else:
                await update.effective_message.reply_text(not_linked_text(tg.id, lang),
                                                          parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        user = dict(row) | {"lang": lang}
        await sync_commands(ctx.bot, ctx.bot_data, tg.id, user)
        try:
            root = storage.user_root(user)
        except HttpError as e:
            await reply(update, f"⚠️ {esc(tr(e, lang))}")
            return
        try:
            await handler(update, ctx, user, root)
        except HttpError as e:
            if update.callback_query:
                try:
                    await update.callback_query.answer(f"⚠️ {tr(e, lang)}", show_alert=True)
                    return
                except BadRequest:
                    pass   # на кнопку уже ответили
            await reply(update, f"⚠️ {esc(tr(e, lang))}")
    return wrapper


async def reply(update: Update, text: str, markup=None, edit: bool = False):
    """Ответ кнопкой — заменой текста сообщения, иначе новым сообщением. Возвращает сообщение."""
    q = update.callback_query
    if edit and q and q.message is not None and q.message.text is not None:
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
            return q.message
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return q.message
    # под фото и видео текст не заменить — тогда новым сообщением
    return await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                                    disable_web_page_preview=True)


# --------------------------------------------------------------- команды --

def help_text(user) -> str:
    lang = user["lang"]
    parts = [
        T(lang, "📤 <b>Upload:</b> just send a file, photo, video or voice message and it is saved to the vault "
                "(now to <code>{0}</code>). To keep a photo uncompressed, send it <i>as a file</i>.",
          esc(label(user["tg_dir"] or DEFAULT_DIR))),
        T(lang, "📂 <b>Files:</b> /files shows folders and files as buttons. Photos and videos open right in the chat, "
                "other files can be downloaded or shared."),
        T(lang, "🔎 <b>Search:</b> type part of a file name."),
        T(lang, "🔗 <b>Link:</b> on a file card, “Share link”: anyone can open it without signing in."),
    ]
    if is_admin(user):
        parts.append(T(lang, "📨 <b>Transfer:</b> /transfer creates a link for someone without an account to send you "
                             "files; /transfers lists them."))
    parts += ["", T(lang, "/files — my files · /upload — where to save · /me — account · /unlink — unlink Telegram"),
              T(lang, "Telegram limits: send to the bot up to {0}, get from the bot up to {1}.",
                limit_text(RECEIVE_LIMIT, lang), limit_text(SEND_LIMIT, lang))]
    return "\n".join(parts)


def home_button(lang: str):
    return InlineKeyboardMarkup([[Btn(T(lang, "📂 My files"), callback_data="home")]])


_link_attempts: dict = {}


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat, tg = update.effective_chat, update.effective_user
    if chat is None or chat.type != ChatType.PRIVATE or tg is None:
        return
    lang = norm_lang(tg.language_code)
    arg = ctx.args[0] if ctx.args else ""
    if arg.startswith("link-"):
        now = time.monotonic()
        tries = [t for t in _link_attempts.get(tg.id, []) if now - t < 600]
        if len(tries) >= 10:
            await update.message.reply_text(T(lang, "Too many attempts. Wait 10 minutes."))
            return
        _link_attempts[tg.id] = tries + [now]
        with db() as con:
            row = core.tg_use_code(con, arg, tg.id, tg.username or tg.full_name or str(tg.id))
            if row is not None:
                core.tg_set_lang(con, row["id"], lang)
        if row is None:
            await update.message.reply_text(T(lang, "⛔️ The link for linking has expired or has already been used.\n"
                                                    "Get a new one on the website: account menu → Telegram bot."))
            return
        user = dict(row) | {"lang": lang}
        await sync_commands(ctx.bot, ctx.bot_data, tg.id, user)
        log.info("telegram linked user=%s tg_id=%s", user["name"], tg.id)
        await update.message.reply_text(
            T(lang, "✅ Telegram is linked to the user <b>{0}</b> on <b>{1}</b>.", esc(user["name"]), esc(HOST))
            + "\n\n" + help_text(user),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=home_button(lang))
        return
    with db() as con:
        row = core.tg_user(con, tg.id)
        if row is not None and row["tg_lang"] != lang:
            core.tg_set_lang(con, row["id"], lang)
    if row is None:
        await update.message.reply_text(not_linked_text(tg.id, lang), parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True)
        return
    user = dict(row) | {"lang": lang}
    await sync_commands(ctx.bot, ctx.bot_data, tg.id, user)
    await update.message.reply_text(T(lang, "👋 Hi, <b>{0}</b>!", esc(user["name"])) + "\n\n" + help_text(user),
                                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                    reply_markup=home_button(lang))


@linked
async def cmd_help(update, ctx, user, root):
    await reply(update, help_text(user))


@linked
async def cmd_me(update, ctx, user, root):
    lang = user["lang"]
    names = [("r", "download"), ("w", "upload"), ("d", "delete"), ("s", "links")]
    perms = ", ".join(T(lang, n) for c, n in names if can(user, c))
    if is_admin(user):
        perms = T(lang, "administrator (all permissions)")
    await reply(update, T(lang, "👤 <b>{0}</b> on {1}\nPermissions: {2}\nVisible folder: <code>/{3}</code>\n"
                                "Files from Telegram are saved to: <code>{4}</code>",
                          esc(user["name"]), esc(HOST), esc(perms or T(lang, "none")), esc(user["home"]),
                          esc(label(user["tg_dir"] or DEFAULT_DIR))))


@linked
async def cmd_unlink(update, ctx, user, root):
    with db() as con:
        core.tg_unlink(con, user["id"])
    ctx.user_data.clear()
    await sync_commands(ctx.bot, ctx.bot_data, update.effective_user.id, None)
    log.info("telegram unlinked user=%s", user["name"])
    await reply(update, T(user["lang"], "Telegram is unlinked. To use the bot again, link it on the website."))


@linked
async def cmd_files(update, ctx, user, root):
    rel = " ".join(ctx.args).strip().strip("/") if ctx.args else ""
    if rel.startswith("~"):
        rel = rel[1:].strip("/")
    await show_folder(update, ctx, user, root, rel, 0, edit=False)


@linked
async def cmd_upload(update, ctx, user, root):
    lang = user["lang"]
    if not can(user, "w"):
        await reply(update, T(lang, "Your account is not allowed to upload files."))
        return
    rel = user["tg_dir"] or DEFAULT_DIR
    await reply(update, T(lang, "📥 Everything you send to the bot is saved to <code>{0}</code>.\n"
                                "To choose another folder, open it with /files and tap “📥 Save here”.", esc(label(rel))),
                InlineKeyboardMarkup([[Btn(T(lang, "📂 Choose a folder"), callback_data="home")]]))


@linked
async def cmd_search(update, ctx, user, root):
    query = " ".join(ctx.args).strip() if ctx.args else ""
    if not query:
        await reply(update, T(user["lang"], "Type what to search for, for example <code>/search report</code>, "
                                            "or just send part of a name."))
        return
    await do_search(update, ctx, user, root, query)


@linked
async def on_text(update, ctx, user, root):
    text = (update.effective_message.text or "").strip()
    if not text:
        return
    draft = ctx.user_data.get("tx")
    if ctx.user_data.pop("tx_wait", False) and draft is not None and is_admin(user):
        draft["label"] = storage.clean_label(text)
        await show_draft(update, ctx, user, draft)
        return
    await do_search(update, ctx, user, root, text)


async def do_search(update, ctx, user, root, query: str):
    lang = user["lang"]
    pattern = query.casefold()
    hits = []
    for parts, info, _path, _d in storage.walk(root, root, 32):
        if pattern in info["name"].casefold():
            hits.append(("/".join(parts), info))
            if len(hits) >= 20:
                break
    if not hits:
        await reply(update, T(lang, "🔎 Nothing found for “{0}”.", esc(query)))
        return
    rows = []
    for rel, info in hits:
        if info["type"] == "dir":
            rows.append([Btn(f"📁 {short(rel, 44)}", callback_data=f"ls:{ref(ctx, rel)}:0")])
        else:
            rows.append([Btn(f"{icon_for(info['name'])} {short(rel, 36)} · {human_size(info['size'], lang)}",
                             callback_data=f"f:{ref(ctx, rel)}")])
    more = T(lang, " (first 20 shown)") if len(hits) >= 20 else ""
    await reply(update, T(lang, "🔎 Found for “{0}”{1}:", esc(query), more), InlineKeyboardMarkup(rows))


# ------------------------------------------------------------ навигация --

async def show_folder(update, ctx, user, root, rel: str, page: int = 0, edit: bool = True):
    lang = user["lang"]
    note = ""
    try:
        target = storage.resolve(root, rel)
        if not target.is_dir():
            await show_file(update, ctx, user, root, rel, edit=edit)
            return
    except HttpError:
        note, rel, target = T(lang, "⚠️ Folder not found, showing the root.") + "\n\n", "", root
    items = [info for info, _p, _l in storage.scan_dir(target, root)]
    dirs = sum(1 for i in items if i["type"] == "dir")
    files = len(items) - dirs
    media = sum(1 for i in items if i["type"] != "dir" and album_kind(i["name"], i["size"]))
    pages = max(1, -(-len(items) // PAGE))
    page = min(max(0, page), pages - 1)
    rows = []
    for info in items[page * PAGE:(page + 1) * PAGE]:
        child = join(rel, info["name"])
        if info["type"] == "dir":
            rows.append([Btn(f"📁 {short(info['name'])}", callback_data=f"ls:{ref(ctx, child)}:0")])
        else:
            rows.append([Btn(f"{icon_for(info['name'])} {short(info['name'], 30)} · {human_size(info['size'], lang)}",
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
    if media and can(user, "r"):
        rows.append([Btn(T(lang, "🖼 Photos and videos ({0})", media), callback_data=f"al:{me}:0")])
    updir = user["tg_dir"] or DEFAULT_DIR
    actions = []
    if rel:
        actions.append(Btn(T(lang, "⬆️ Up"), callback_data=f"ls:{ref(ctx, parent(rel))}:0"))
    if rel and can(user, "s") and can(user, "r"):
        actions.append(Btn(T(lang, "🔗 Folder"), callback_data=f"sh:{me}"))
    if actions:
        rows.append(actions)
    if can(user, "w") and updir != rel:
        rows.append([Btn(T(lang, "📥 Save here"), callback_data=f"here:{me}")])
    text = f"{note}📂 <b>{esc(label(rel))}</b>\n"
    text += f"{plural(dirs, 'folder', lang)}, {plural(files, 'file', lang)}" if items else T(lang, "The folder is empty.")
    if can(user, "w") and updir == rel:
        text += "\n" + T(lang, "📥 Everything you send to the bot is saved here.")
    await reply(update, text, InlineKeyboardMarkup(rows) if rows else None, edit=edit)


async def show_file(update, ctx, user, root, rel: str, edit: bool = True, note: str = ""):
    lang = user["lang"]
    path = storage.resolve(root, rel)
    if path.is_dir():
        await show_folder(update, ctx, user, root, rel, 0, edit)
        return
    st = path.stat()
    encrypted, size = vaultcrypt.file_info(path)
    name = rel.rsplit("/", 1)[-1]
    kind = media_kind(name, size)
    if kind and can(user, "r"):
        # фото и видео — сразу в чат, а не карточкой с кнопкой «Скачать»
        await send_preview(update, ctx, user, rel, path, st, size, encrypted, kind)
        return
    me = ref(ctx, rel)
    rows = []
    if can(user, "r"):
        too_big = size > SEND_LIMIT
        rows.append([Btn(T(lang, "⬇️ Download") + (T(lang, " (as a link)") if too_big else ""), callback_data=f"get:{me}")])
    if can(user, "s") and can(user, "r"):
        rows.append([Btn(T(lang, "🔗 Share link"), callback_data=f"sh:{me}")])
    if can(user, "d"):
        rows.append([Btn(T(lang, "🗑 Delete"), callback_data=f"rm:{me}")])
    rows.append([Btn(T(lang, "« Back"), callback_data=f"ls:{ref(ctx, parent(rel))}:0")])
    text = (f"{note}{icon_for(name)} <b>{esc(name)}</b>\n"
            f"{human_size(size, lang)} · {fmt_time(st.st_mtime, lang)}\n"
            f"📂 <code>{esc(label(parent(rel)))}</code>")
    await reply(update, text, InlineKeyboardMarkup(rows), edit=edit)


# ------------------------------------------------------- фото и видео --
# Telegram показывает фото картинкой (до 10 МБ, сжимая), видео — роликом с плеером.
# Отправленный файл Telegram запоминает: повторно он уходит по file_id мгновенно.

MEDIA_KINDS = {
    **dict.fromkeys(("jpg", "jpeg", "png", "webp"), "photo"),
    **dict.fromkeys(("mp4", "m4v", "mov", "webm"), "video"),
    "gif": "animation",
    **dict.fromkeys(("mp3", "m4a"), "audio"),
}
CHAT_ACTION = {"photo": ChatAction.UPLOAD_PHOTO, "video": ChatAction.UPLOAD_VIDEO,
               "animation": ChatAction.UPLOAD_VIDEO, "audio": ChatAction.UPLOAD_VOICE}


def media_kind(name: str, size) -> str | None:
    """Как показать файл в чате: photo / video / animation / audio, или None — обычным файлом."""
    kind = MEDIA_KINDS.get(ext_of(name))
    if kind is None or not size or size > SEND_LIMIT or (kind == "photo" and size > PHOTO_LIMIT):
        return None
    return kind


def album_kind(name: str, size) -> str | None:
    """В альбом Telegram берёт только фото и видео."""
    kind = media_kind(name, size)
    return kind if kind in ("photo", "video") else None


def file_key(path: Path, st) -> tuple:
    return str(path), st.st_mtime_ns, st.st_size


def remember(ctx, path: Path, st, kind: str, msg) -> None:
    obj = (msg.photo[-1] if msg.photo else None) if kind == "photo" else getattr(msg, kind, None)
    if obj is None:
        return
    cache = ctx.bot_data.setdefault("fids", {})
    if len(cache) > 2000:
        for k in list(cache)[:1000]:
            del cache[k]
    cache[file_key(path, st)] = (kind, obj.file_id)


def cached_id(ctx, path: Path, st, kind: str):
    hit = ctx.bot_data.get("fids", {}).get(file_key(path, st))
    return hit[1] if hit and hit[0] == kind else None


@asynccontextmanager
async def prepared(path: Path, name: str, encrypted: bool):
    """Что отдать Telegram: сам файл, его расшифрованную копию (свой Bot API сервер) или байты."""
    tmp_dir = None
    try:
        if not encrypted:
            # в режиме --local библиотека передаёт серверу путь file:///files/..., и он читает файл с диска сам
            yield path
        elif LOCAL:
            # файл на диске зашифрован: Bot API серверу отдаём расшифрованную копию и сразу её удаляем
            tmp_dir = TGAPI_DIR / "vault-send" / secrets.token_hex(8)
            tmp_dir.mkdir(parents=True, mode=0o755)
            copy = tmp_dir / safe_filename(name, "file")
            await asyncio.to_thread(decrypt_copy, path, copy)
            yield copy
        else:
            yield await asyncio.to_thread(vaultcrypt.read_all, path)   # до 50 МБ — в памяти
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


TIMEOUTS = {"read_timeout": 3600, "write_timeout": 3600, "connect_timeout": 30}


async def send_media(ctx, chat_id: int, kind: str, path: Path, st, name: str, encrypted: bool,
                     caption: str, markup=None):
    method = getattr(ctx.bot, f"send_{kind}")
    extra = {"supports_streaming": True} if kind == "video" else {}
    common = {"caption": caption, "parse_mode": ParseMode.HTML, "reply_markup": markup, **TIMEOUTS}
    fid = cached_id(ctx, path, st, kind)
    if fid:
        try:
            return await method(chat_id, **{kind: fid}, **extra, **common)
        except BadRequest:
            ctx.bot_data["fids"].pop(file_key(path, st), None)
    async with prepared(path, name, encrypted) as data:
        try:
            msg = await method(chat_id, **{kind: data}, filename=name, **extra, **common)
        except BadRequest as e:
            # Telegram не принял файл как фото или видео (размеры, формат) — отправим обычным файлом
            log.info("send_%s %s: %s — sending as a document", kind, name, e)
            return await ctx.bot.send_document(chat_id, document=data, filename=name, **common)
    remember(ctx, path, st, kind, msg)
    return msg


async def send_preview(update, ctx, user, rel: str, path: Path, st, size: int, encrypted: bool, kind: str):
    lang = user["lang"]
    q = update.callback_query
    if q:
        await q.answer(T(lang, "Sending…"))
    if encrypted:
        ensure_key()
    name = rel.rsplit("/", 1)[-1]
    me = ref(ctx, rel)
    rows = []
    if kind in ("photo", "animation"):   # Telegram сжимает фото и переделывает gif — оригинал отдельно
        rows.append([Btn(T(lang, "⬇️ Original file"), callback_data=f"get:{me}")])
    row = []
    if can(user, "s"):
        row.append(Btn(T(lang, "🔗 Link"), callback_data=f"sh:{me}"))
    if can(user, "d"):
        row.append(Btn(T(lang, "🗑 Delete"), callback_data=f"rm:{me}"))
    if row:
        rows.append(row)
    caption = (f"{icon_for(name)} <b>{esc(name)}</b>\n{human_size(size, lang)} · {fmt_time(st.st_mtime, lang)}\n"
               f"📂 <code>{esc(label(parent(rel)))}</code>")
    chat_id = update.effective_chat.id
    await ctx.bot.send_chat_action(chat_id, CHAT_ACTION[kind])
    await send_media(ctx, chat_id, kind, path, st, name, encrypted, caption, InlineKeyboardMarkup(rows) if rows else None)
    log.info("preview (telegram) user=%s file=%s size=%d", user["name"], rel, size)


def album_batches(items: list) -> list:
    """Альбомы по 10 штук, но не больше ALBUM_BYTES в одном."""
    batches, cur, total = [], [], 0
    for info in items:
        if cur and (len(cur) == 10 or total + info["size"] > ALBUM_BYTES):
            batches.append(cur)
            cur, total = [], 0
        cur.append(info)
        total += info["size"]
    if cur:
        batches.append(cur)
    return batches


async def send_album(update, ctx, user, root, rel: str, page: int):
    lang = user["lang"]
    q = update.callback_query
    if not can(user, "r"):
        await q.answer(T(lang, "No permission to download"), show_alert=True)
        return
    folder = storage.resolve(root, rel)
    items = [i for i, _p, _l in storage.scan_dir(folder, root)
             if i["type"] != "dir" and album_kind(i["name"], i["size"])] if folder.is_dir() else []
    batches = album_batches(items)
    if not batches:
        await q.answer(T(lang, "There are no photos or videos here"), show_alert=True)
        return
    page = min(max(0, page), len(batches) - 1)
    batch = batches[page]
    await q.answer(T(lang, "Sending…"))
    chat_id = update.effective_chat.id
    await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
    entries = []
    for info in batch:
        path = storage.resolve(root, join(rel, info["name"]))
        encrypted, size = vaultcrypt.file_info(path)
        entries.append((path, path.stat(), info["name"], encrypted, album_kind(info["name"], size)))
    if any(e[3] for e in entries):
        ensure_key()
    sent = False
    if len(entries) > 1:
        try:
            async with AsyncExitStack() as stack:
                media = []
                for path, st, name, encrypted, kind in entries:
                    data = cached_id(ctx, path, st, kind)
                    if data is None:
                        data = await stack.enter_async_context(prepared(path, name, encrypted))
                        if LOCAL and isinstance(data, Path):
                            data = data.as_uri()   # свой Bot API сервер прочитает файл с диска
                    cls, extra = (InputMediaPhoto, {}) if kind == "photo" else (InputMediaVideo, {"supports_streaming": True})
                    media.append(cls(media=data, caption=esc(name), parse_mode=ParseMode.HTML,
                                     filename=None if isinstance(data, str) else name, **extra))
                msgs = await ctx.bot.send_media_group(chat_id, media, **TIMEOUTS)
            for (path, st, _n, _e, kind), m in zip(entries, msgs):
                remember(ctx, path, st, kind, m)
            sent = True
        except BadRequest as e:
            log.info("album %s: %s — sending one by one", rel, e)
    if not sent:   # один файл или Telegram не принял альбом — по одному (что не примет как фото — файлом)
        for path, st, name, encrypted, kind in entries:
            await send_media(ctx, chat_id, kind, path, st, name, encrypted, esc(name))
    log.info("album (telegram) user=%s folder=%s page=%d files=%d", user["name"], rel, page, len(entries))
    if len(batches) > 1:
        first = sum(len(b) for b in batches[:page]) + 1
        text = T(lang, "🖼 <b>{0}</b>: {1}–{2} of {3}", esc(label(rel)), first, first + len(batch) - 1, len(items))
        kb = None
        if page + 1 < len(batches):
            kb = InlineKeyboardMarkup([[Btn(T(lang, "▶️ Next {0}", len(batches[page + 1])),
                                            callback_data=f"al:{ref(ctx, rel)}:{page + 1}")]])
        await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


# ----------------------------------------------------------- скачивание --

SHARE_PRESETS = {
    "d1": (86400, None, "valid for 1 day"),
    "d7": (7 * 86400, None, "valid for 7 days"),
    "d30": (30 * 86400, None, "valid for 30 days"),
    "once": (7 * 86400, 1, "one-time, valid for 7 days"),
    "inf": (None, None, "no expiry"),
}


def make_share(user, root, rel: str, preset: str):
    if not (can(user, "s") and can(user, "r")):
        raise HttpError(403, "Your account is not allowed to share links")
    path = storage.resolve(root, rel)
    expires_in, max_dl, desc = SHARE_PRESETS[preset]
    store = str(path.relative_to(FILES_DIR)) if path != FILES_DIR else ""
    with db() as con:
        share = core.create_share(con, store, user["id"], int(time.time()) + expires_in if expires_in else None, max_dl)
    url = f"{PUBLIC_URL}/s/{share['token']}" if PUBLIC_URL else f"/s/{share['token']}"
    log.info("share create (telegram) user=%s path=/%s preset=%s", user["name"], store, preset)
    return url, T(user["lang"], desc)


async def send_file(update, ctx, user, root, rel: str):
    """Отправить файл как есть (документом); больше лимита Telegram — ссылкой."""
    lang = user["lang"]
    q = update.callback_query
    if not can(user, "r"):
        await q.answer(T(lang, "No permission to download"), show_alert=True)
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
            await reply(update, T(lang, "📦 <b>{0}</b> ({1}) is larger than the Telegram limit ({2}).\n\n"
                                        "Download it with the link (valid for 1 day):\n{3}",
                                  esc(name), human_size(size, lang), limit_text(SEND_LIMIT, lang), esc(url)))
        else:
            link = site_link(parent(rel))
            await reply(update, T(lang, "📦 <b>{0}</b> is larger than the Telegram limit ({1}).", esc(name),
                                  limit_text(SEND_LIMIT, lang)) + " "
                        + (T(lang, "Download it on the website: {0}", esc(link)) if link
                           else T(lang, "Download it on the website.")))
        return
    await q.answer(T(lang, "Sending…"))
    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
    async with prepared(path, name, encrypted) as document:
        await ctx.bot.send_document(
            update.effective_chat.id, document=document, filename=name,
            caption=f"{icon_for(name)} {esc(label(rel))}", parse_mode=ParseMode.HTML, **TIMEOUTS)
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


def is_media_file(root: Path, rel: str) -> bool:
    path = storage.resolve(root, rel)
    return not path.is_dir() and media_kind(path.name, vaultcrypt.plain_size(path)) is not None


async def share_menu(update, ctx, user, root, rel: str):
    lang = user["lang"]
    me = ref(ctx, rel)
    name = rel.rsplit("/", 1)[-1] or HOST
    path = storage.resolve(root, rel)
    # из-под фото меню приходит отдельным сообщением — «Назад» его просто закрывает
    back = "x" if is_media_file(root, rel) else (f"ls:{me}:0" if path.is_dir() else f"f:{me}")
    rows = [
        [Btn(T(lang, "1 day"), callback_data=f"mk:{me}:d1"), Btn(T(lang, "7 days"), callback_data=f"mk:{me}:d7"),
         Btn(T(lang, "30 days"), callback_data=f"mk:{me}:d30")],
        [Btn(T(lang, "One-time"), callback_data=f"mk:{me}:once"), Btn(T(lang, "No expiry"), callback_data=f"mk:{me}:inf")],
        [Btn(T(lang, "« Back"), callback_data=back)],
    ]
    await reply(update, T(lang, "🔗 Link to <b>{0}</b>\nAnyone with it can download without signing in. "
                                "How long should it work?", esc(name)), InlineKeyboardMarkup(rows), edit=True)


# ------------------------------------------------------------ удаление --

async def ask_delete(update, ctx, user, root, rel: str):
    lang = user["lang"]
    if not can(user, "d"):
        await update.callback_query.answer(T(lang, "No permission to delete"), show_alert=True)
        return
    entry = storage.resolve_entry(root, rel)
    me = ref(ctx, rel)
    name = esc(rel.rsplit("/", 1)[-1])
    if entry.is_dir() and not entry.is_symlink():
        text = T(lang, "🗑 Delete the folder <b>{0}</b> with everything in it?\nThis cannot be undone.", name)
    else:
        text = T(lang, "🗑 Delete the file <b>{0}</b>?\nThis cannot be undone.", name)
    cancel = "x" if is_media_file(root, rel) else f"f:{me}"
    await reply(update, text, InlineKeyboardMarkup([[Btn(T(lang, "Yes, delete"), callback_data=f"rmy:{me}"),
                                                     Btn(T(lang, "Cancel"), callback_data=cancel)]]), edit=True)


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
    await update.callback_query.answer(T(user["lang"], "Deleted"))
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
    lang = user["lang"]
    msg = update.effective_message
    if not can(user, "w"):
        await msg.reply_text(T(lang, "Your account is not allowed to upload files."))
        return
    att, raw_name = pick_attachment(msg)
    if att is None:
        return
    name = safe_filename(raw_name, "file")
    size = att.file_size or 0
    if size > RECEIVE_LIMIT:
        link = site_link(user["tg_dir"] or DEFAULT_DIR)
        await msg.reply_text(
            T(lang, "📦 The file is larger than {0}: Telegram does not let bots download such files.",
              limit_text(RECEIVE_LIMIT, lang)) + "\n"
            + (T(lang, "Upload it on the website: {0}", link) if link else T(lang, "Upload it on the website.")),
            disable_web_page_preview=True)
        return
    free = shutil.disk_usage(FILES_DIR).free
    if size > free - MIN_FREE:
        await msg.reply_text(T(lang, "💾 Not enough space on the server ({0} free).",
                               human_size(max(0, free - MIN_FREE), lang)))
        return
    dest_rel = user["tg_dir"] or DEFAULT_DIR
    try:
        dest = ensure_dir(root, dest_rel)
    except HttpError:
        dest_rel, dest = "", root
    ensure_key()
    status = await msg.reply_text(T(lang, "⏳ Receiving <b>{0}</b> ({1})…", esc(name), human_size(size, lang)),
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
        await status.edit_text(T(lang, "❌ Could not save {0}: {1}", esc(name), esc(tr(e, lang))), parse_mode=ParseMode.HTML)
        return
    rel = join(dest_rel, final.name)
    saved = vaultcrypt.plain_size(final)
    log.info("upload (telegram) user=%s file=%s size=%d", user["name"], rel, saved)
    rows = [[Btn(T(lang, "📂 Open folder"), callback_data=f"ls:{ref(ctx, dest_rel)}:0")]]
    if can(user, "s") and can(user, "r"):
        rows[0].insert(0, Btn(T(lang, "🔗 Link"), callback_data=f"sh:{ref(ctx, rel)}"))
    renamed = "\n" + T(lang, "(the name was taken, saved as “{0}”)", esc(final.name)) if final.name != name else ""
    await status.edit_text(T(lang, "✅ Saved: <code>{0}</code> · {1}", esc(label(rel)), human_size(saved, lang)) + renamed,
                           parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


# ------------------------------------------------------------- кнопки --

@linked
async def on_callback(update, ctx, user, root):
    lang = user["lang"]
    q = update.callback_query
    data = q.data or ""
    if data == "noop":
        await q.answer()
        return
    if data == "x":   # «Отмена» / «Назад» под фото — просто убрать сообщение
        await q.answer()
        try:
            await q.message.delete()
        except TelegramError:
            pass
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
    if kind == "tx":
        await on_transfer_button(update, ctx, user, key, arg)
        return
    rel = deref(ctx, key)
    if rel is None:
        await q.answer(T(lang, "The menu is outdated, open /files again"), show_alert=True)
        return
    if kind == "ls":
        await q.answer()
        await show_folder(update, ctx, user, root, rel, int(arg or 0))
    elif kind == "f":
        path = storage.resolve(root, rel)
        if not (not path.is_dir() and can(user, "r") and media_kind(path.name, vaultcrypt.plain_size(path))):
            await q.answer()   # фото и видео отвечают на кнопку сами («Отправляю…»)
        await show_file(update, ctx, user, root, rel)
    elif kind == "al":
        await send_album(update, ctx, user, root, rel, int(arg or 0))
    elif kind == "get":
        await send_file(update, ctx, user, root, rel)
    elif kind == "sh":
        if not (can(user, "s") and can(user, "r")):
            await q.answer(T(lang, "No permission to share links"), show_alert=True)
            return
        await q.answer()
        await share_menu(update, ctx, user, root, rel)
    elif kind == "mk" and arg in SHARE_PRESETS:
        url, desc = make_share(user, root, rel, arg)
        await q.answer(T(lang, "Link created"))
        name = rel.rsplit("/", 1)[-1] or HOST
        await update.effective_chat.send_message(
            T(lang, "🔗 <b>{0}</b> — {1}. Open or forward the link; the download starts without signing in:\n{2}",
              esc(name), esc(desc), esc(url)), parse_mode=ParseMode.HTML)
    elif kind == "rm":
        await q.answer()
        await ask_delete(update, ctx, user, root, rel)
    elif kind == "rmy":
        await do_delete(update, ctx, user, root, rel)
    elif kind == "here":
        if not can(user, "w"):
            await q.answer(T(lang, "No permission to upload"), show_alert=True)
            return
        storage.resolve(root, rel)
        with db() as con:
            core.tg_set_dir(con, user["id"], rel)
        user = user | {"tg_dir": rel}
        await q.answer(T(lang, "📥 Files are now saved to {0}", label(rel)), show_alert=True)
        await show_folder(update, ctx, user, root, rel, 0)
    else:
        await q.answer()


# ------------------------------------------------------------ передачи --
# Как на сайте: администратор создаёт ссылку /u/<token>, человек без аккаунта один раз
# отправляет по ней файлы и получает ссылку на скачивание /t/<dl_token>. Когда файлы
# пришли, сайт помечает передачу (notified = 0), а бот сообщает о ней создателю.

def transfer_link(kind: str, token: str) -> str:
    return f"{PUBLIC_URL}/{kind}/{token}" if PUBLIC_URL else f"/{kind}/{token}"


def transfer_name(t, lang: str) -> str:
    return t["label"] or T(lang, "Transfer #{0}", t["id"])


def limit_label(max_bytes, lang: str) -> str:
    if not max_bytes:
        return T(lang, "No limit")
    gb, rest = divmod(max_bytes, 1024**3)
    return T(lang, "up to {0}", T(lang, "{0} GB", gb) if gb and not rest else Size(max_bytes))


def transfer_state(t, now: float) -> str:
    if t["state"] in ("done", "sending"):
        return t["state"]
    return "expired" if t["expires"] <= now else "open"


def get_transfer(tid: int):
    with db() as con:
        return con.execute("SELECT t.*, u.name AS owner FROM transfers t LEFT JOIN users u ON u.id = t.uid "
                           "WHERE t.id = ?", (tid,)).fetchone()


def transfer_folder(t):
    """Папка с файлами передачи или None (как transfer_dir на сайте)."""
    if not t["path"]:
        return None
    try:
        p = FILES_DIR.joinpath(*storage.split_rel(t["path"]))
    except HttpError:
        return None
    if p == FILES_DIR or p.is_symlink() or not p.is_dir() or not storage.inside(p.resolve(), FILES_DIR):
        return None
    return p


def remove_transfer(tid: int) -> str:
    """Удалить передачу с файлами: ok / gone / busy (по ссылке прямо сейчас отправляют файлы)."""
    now = int(time.time())
    with db() as con:
        t = con.execute("SELECT * FROM transfers WHERE id = ?", (tid,)).fetchone()
        if t is None:
            return "gone"
        # незаконченные загрузки живут в памяти сайта — пока отправка идёт, удалять её может только сайт
        cur = con.execute("DELETE FROM transfers WHERE id = ? AND NOT (state = 'sending' AND COALESCE(active, 0) >= ?)",
                          (tid, now - TRANSFER_STALE))
        if cur.rowcount == 0:
            return "busy"
        folder = transfer_folder(t)
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
            core.share_paths_removed(con, t["path"])
    return "ok"


def new_draft(ctx, text: str = "") -> dict:
    last = ctx.user_data.get("tx_last", {})
    draft = {"label": storage.clean_label(text), "gb": last.get("gb", 1), "days": last.get("days", 7)}
    ctx.user_data["tx"] = draft
    ctx.user_data.pop("tx_wait", None)
    return draft


def draft_view(d: dict, lang: str):
    def mark(on: bool, text: str) -> str:
        return "✓ " + text if on else text
    text = "\n".join([
        T(lang, "📨 <b>New transfer</b>"),
        T(lang, "The person opens the link, sends files once (no account needed) and gets a download link to pass on."),
        "",
        T(lang, "Label: {0}", f"<b>{esc(d['label'])}</b>" if d["label"] else "—"),
        T(lang, "Size limit: {0}", T(lang, "{0} GB", d["gb"]) if d["gb"] else T(lang, "No limit")),
        T(lang, "Files are kept for: {0}", plural(d["days"], "day", lang)),
    ])
    sizes = [Btn(mark(d["gb"] == g, T(lang, "{0} GB", g)), callback_data=f"tx:gb:{g}") for g in TRANSFER_SIZES_GB]
    sizes.append(Btn(mark(not d["gb"], T(lang, "Unlimited")), callback_data="tx:gb:0"))
    days = [Btn(mark(d["days"] == n, plural(n, "day", lang)), callback_data=f"tx:d:{n}") for n in core.TRANSFER_DAYS]
    rows = [sizes, days,
            [Btn(T(lang, "✏️ Label"), callback_data="tx:lbl")],
            [Btn(T(lang, "✅ Create link"), callback_data="tx:go"), Btn(T(lang, "Cancel"), callback_data="tx:x")]]
    return text, InlineKeyboardMarkup(rows)


async def show_draft(update, ctx, user, d: dict, edit: bool = False):
    """Черновик передачи в чате один: новый (после ввода подписи) заменяет прежний."""
    text, kb = draft_view(d, user["lang"])
    msg = await reply(update, text, kb, edit=edit)
    old, d["mid"] = d.get("mid"), msg.message_id
    for mid in (old, ctx.user_data.pop("tx_prompt", None) if not edit else None):
        if mid and mid != d["mid"]:
            try:
                await ctx.bot.delete_message(update.effective_chat.id, mid)
            except TelegramError:
                pass


@linked
async def cmd_transfer(update, ctx, user, root):
    if not is_admin(user):
        await reply(update, T(user["lang"], "Only an administrator can create transfers."))
        return
    await show_draft(update, ctx, user, new_draft(ctx, " ".join(ctx.args or [])))


@linked
async def cmd_transfers(update, ctx, user, root):
    if not is_admin(user):
        await reply(update, T(user["lang"], "Only an administrator can create transfers."))
        return
    await show_transfers(update, ctx, user, 0, edit=False)


async def show_transfers(update, ctx, user, page: int = 0, edit: bool = True):
    lang = user["lang"]
    with db() as con:
        items = core.list_transfers(con)
    new = [Btn(T(lang, "➕ New transfer"), callback_data="tx:new")]
    if not items:
        await reply(update, T(lang, "📨 <b>Transfers</b>") + "\n" +
                    T(lang, "No transfers yet. A transfer link lets someone without an account send you files once."),
                    InlineKeyboardMarkup([new]), edit=edit)
        return
    now = time.time()
    pages = max(1, -(-len(items) // PAGE))
    page = min(max(0, page), pages - 1)
    rows = []
    for t in items[page * PAGE:(page + 1) * PAGE]:
        state, name = transfer_state(t, now), short(transfer_name(t, lang), 26)
        if state == "done":
            line = f"📁 {name} · {plural(t['files'], 'file', lang)} · {human_size(t['bytes'], lang)}"
        elif state == "sending":
            line = f"⏳ {name} · {T(lang, 'Files are being sent…')}"
        elif state == "expired":
            line = f"⌛ {name} · {T(lang, 'The link has expired')}"
        else:
            line = f"📨 {name} · {T(lang, 'Waiting for files')}"
        rows.append([Btn(line, callback_data=f"tx:o:{t['id']}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(Btn("◀️", callback_data=f"tx:ls:{page - 1}"))
        nav.append(Btn(f"{page + 1} / {pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(Btn("▶️", callback_data=f"tx:ls:{page + 1}"))
        rows.append(nav)
    rows.append(new)
    await reply(update, T(lang, "📨 <b>Transfers</b>: {0}", len(items)) + "\n"
                + T(lang, "Tap a transfer to see its links or delete it."), InlineKeyboardMarkup(rows), edit=edit)


async def show_transfer(update, ctx, user, tid: int, edit: bool = True):
    lang = user["lang"]
    t = get_transfer(tid)
    if t is None:
        await update.callback_query.answer(T(lang, "Transfer not found"), show_alert=True)
        await show_transfers(update, ctx, user, 0)
        return
    state = transfer_state(t, time.time())
    lines = [f"📨 <b>{esc(transfer_name(t, lang))}</b>"]
    share = None
    if state == "done":
        url = transfer_link("t", t["dl_token"])
        lines += [T(lang, "Received {0} · {1}", plural(t["files"], "file", lang), Size(t["bytes"])),
                  T(lang, "Downloads: {0}", t["downloads"]),
                  T(lang, "The files will be deleted on {0}", fmt_time(t["delete_at"], lang)),
                  "", T(lang, "Download link:"), esc(url)]
        share = share_button(T(lang, "↗️ Send the link"), url)
    elif state == "sending":
        lines.append(T(lang, "Files are being sent…"))
    else:
        limit = limit_label(t["max_bytes"], lang)
        lines.append((T(lang, "Waiting for files") if state == "open" else T(lang, "The link has expired")) + " · " + limit)
        if state == "open":
            url = transfer_link("u", t["token"])
            lines += ["", T(lang, "Link for sending (works once, until {0}):", fmt_time(t["expires"], lang)), esc(url)]
            share = share_button(T(lang, "↗️ Send the link"), url, T(lang, "Send me files with this link"))
    lines += ["", T(lang, "Created {0} by {1}", fmt_time(t["created"], lang), esc(t["owner"] or "—"))]
    rows = []
    top = [b for b in (Btn(T(lang, "📂 Open folder"), callback_data=f"tr:{t['id']}") if state == "done" else None,
                       share) if b]
    if top:
        rows.append(top)
    rows.append([Btn(T(lang, "🗑 Delete"), callback_data=f"tx:rm:{t['id']}"), Btn(T(lang, "« Back"), callback_data="tx:ls:0")])
    await reply(update, "\n".join(lines), InlineKeyboardMarkup(rows), edit=edit)


async def on_transfer_button(update, ctx, user, action: str, arg: str):
    lang = user["lang"]
    q = update.callback_query
    if not is_admin(user):
        await q.answer(T(lang, "Only an administrator can create transfers."), show_alert=True)
        return
    num = int(arg) if arg.isdigit() else 0
    if action == "ls":
        await q.answer()
        await show_transfers(update, ctx, user, num)
        return
    if action == "o":
        await q.answer()
        await show_transfer(update, ctx, user, num)
        return
    if action == "new":
        await q.answer()
        await show_draft(update, ctx, user, new_draft(ctx), edit=True)
        return
    if action == "rm":
        t = get_transfer(num)
        if t is None:
            await q.answer(T(lang, "Transfer not found"), show_alert=True)
            return
        await q.answer()
        what = (T(lang, "The download link stops working and the received files are deleted.") if t["state"] == "done"
                else T(lang, "The link for sending stops working."))
        await reply(update, T(lang, "🗑 Delete transfer “{0}”?", esc(transfer_name(t, lang))) + "\n" + what,
                    InlineKeyboardMarkup([[Btn(T(lang, "Yes, delete"), callback_data=f"tx:rmy:{num}"),
                                           Btn(T(lang, "Cancel"), callback_data=f"tx:o:{num}")]]), edit=True)
        return
    if action == "rmy":
        result = await asyncio.to_thread(remove_transfer, num)
        if result == "busy":
            await q.answer(T(lang, "Files are being sent with this link right now. Try again later or delete "
                                   "the transfer on the website."), show_alert=True)
            return
        if result == "ok":
            log.info("transfer delete (telegram) by=%s id=%s", user["name"], num)
        await q.answer(T(lang, "Transfer deleted"))
        await show_transfers(update, ctx, user, 0)
        return
    # дальше — черновик новой передачи
    draft = ctx.user_data.get("tx")
    if draft is None:
        await q.answer(T(lang, "The menu is outdated, send /transfer again"), show_alert=True)
        return
    if action == "gb" and (num in TRANSFER_SIZES_GB or num == 0):
        draft["gb"] = num
    elif action == "d" and num in core.TRANSFER_DAYS:
        draft["days"] = num
    elif action == "lbl":
        ctx.user_data["tx_wait"] = True
        await q.answer()
        prompt = await update.effective_chat.send_message(
            T(lang, "✏️ Send the label as a message, for example: <i>{0}</i>. It is shown in the list of transfers "
                    "and in the notification.", T(lang, "from Anna")), parse_mode=ParseMode.HTML)
        ctx.user_data["tx_prompt"] = prompt.message_id
        return
    elif action == "x":
        ctx.user_data.pop("tx", None)
        ctx.user_data.pop("tx_wait", None)
        await q.answer()
        try:
            await q.message.delete()
        except TelegramError:
            pass
        return
    elif action == "go":
        await create_transfer(update, ctx, user, draft)
        return
    await q.answer()
    await show_draft(update, ctx, user, draft, edit=True)


async def create_transfer(update, ctx, user, d: dict):
    lang = user["lang"]
    q = update.callback_query
    if ctx.user_data.pop("tx", None) is not d:   # двойное нажатие
        await q.answer()
        return
    ctx.user_data.pop("tx_wait", None)
    ctx.user_data["tx_last"] = {"gb": d["gb"], "days": d["days"]}
    base = "Передачи" if lang == "ru" else "Transfers"
    with db() as con:
        t = core.create_transfer(con, user["id"], d["label"], d["gb"] * 1024**3 if d["gb"] else None, d["days"], base)
    log.info("transfer create (telegram) by=%s id=%s limit=%s days=%s", user["name"], t["id"], d["gb"] or None, d["days"])
    await q.answer(T(lang, "Link created"))
    url = transfer_link("u", t["token"])
    limit = limit_label(t["max_bytes"], lang)
    lines = [T(lang, "✅ <b>{0}</b>: the link for sending files is ready", esc(transfer_name(t, lang))), esc(url), "",
             T(lang, "Forward it to the person. It works once, until {0}. Limit: {1}. The files are kept for {2} "
                     "after they are sent.", fmt_time(t["expires"], lang), limit, plural(t["days"], "day", lang)),
             T(lang, "When the files arrive, I will message you here.")]
    if not url.startswith("http"):
        lines.append(T(lang, "Add the website address in front of the link."))
    rows = []
    share = share_button(T(lang, "↗️ Send the link"), url, T(lang, "Send me files with this link"))
    if share:
        rows.append([share])
    rows.append([Btn(T(lang, "📨 All transfers"), callback_data="tx:ls:0")])
    await reply(update, "\n".join(lines), InlineKeyboardMarkup(rows), edit=True)


async def open_transfer(update, ctx, user, root, key: str):
    q = update.callback_query
    with db() as con:
        t = core.get_transfer_by_id(con, int(key)) if key.isdigit() else None
    folder = FILES_DIR.joinpath(*t["path"].split("/")) if t and t["path"] else None
    if t is None or folder is None or not can(user, "a") or not storage.inside(folder, root) or not folder.is_dir():
        await q.answer(T(user["lang"], "The transfer has already been deleted"), show_alert=True)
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
    if isinstance(update, Update) and update.effective_chat:
        lang = norm_lang(update.effective_user.language_code if update.effective_user else None)
        try:
            await update.effective_chat.send_message(T(lang, "⚠️ Error: {0}", ctx.error))
        except TelegramError:
            pass


# --------------------------------------------------------------- запуск --

async def post_init(app):
    me = app.bot
    with db() as con:
        core.meta_set(con, "tg_bot", me.username)   # сайт покажет ссылку на бота
        users = con.execute("SELECT * FROM users WHERE tg_id IS NOT NULL").fetchall()
    await me.set_my_commands(commands("en"))
    await me.set_my_commands(commands("ru"), language_code="ru")
    for u in users:   # меню с передачами — администраторам, остальным — общее
        await sync_commands(me, app.bot_data, u["tg_id"], dict(u) | {"lang": u["tg_lang"] or "en"})
    app.create_task(notify_loop(app), name="transfer-notifications")
    log.info("bot @%s started (%s mode, receive up to %s, send up to %s)", me.username,
             "local Bot API server" if LOCAL else "api.telegram.org",
             limit_text(RECEIVE_LIMIT, "en"), limit_text(SEND_LIMIT, "en"))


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


def add_handlers(app) -> None:
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler(["files", "ls"], cmd_files, filters=private))
    app.add_handler(CommandHandler(["upload", "folder"], cmd_upload, filters=private))
    app.add_handler(CommandHandler("search", cmd_search, filters=private))
    app.add_handler(CommandHandler("transfer", cmd_transfer, filters=private))
    app.add_handler(CommandHandler("transfers", cmd_transfers, filters=private))
    app.add_handler(CommandHandler(["me", "whoami"], cmd_me, filters=private))
    app.add_handler(CommandHandler("unlink", cmd_unlink, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    media = (filters.Document.ALL | filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE
             | filters.VIDEO_NOTE | filters.ANIMATION)
    app.add_handler(MessageHandler(private & media, on_file))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)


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
    add_handlers(app)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
