"""Сообщения сайта и бота на двух языках.

В коде сообщения пишутся по-английски; здесь — их русский перевод (словарь RU).
Сайт выбирает язык по заголовку X-Lang (его шлёт интерфейс) или Accept-Language,
бот — по языку Telegram у пользователя. Только стандартная библиотека.

  M("File is too large (limit {0})", Size(n))  — сообщение с подстановками,
  tr(msg, "ru")                                 — текст на нужном языке.
"""

LANGS = ("en", "ru")


class M:
    """Сообщение, которое переводится в момент показа: шаблон + аргументы."""
    __slots__ = ("text", "args")

    def __init__(self, text: str, *args):
        self.text = text
        self.args = args

    def tr(self, lang: str) -> str:
        s = RU.get(self.text, self.text) if lang == "ru" else self.text
        if not self.args:
            return s
        return s.format(*(tr(a, lang) if isinstance(a, M) else a for a in self.args))

    def __str__(self) -> str:
        return self.tr("en")

    def __repr__(self) -> str:
        return f"M({self.text!r})"


class Size(M):
    """Размер файла: «3.4 MB» / «3,4 МБ»."""
    __slots__ = ()

    def __init__(self, n):
        super().__init__("", n)

    def tr(self, lang: str) -> str:
        return human_size(self.args[0], lang)


def tr(msg, lang: str = "en") -> str:
    """Текст сообщения (str, M или исключение с M внутри) на языке lang."""
    if isinstance(msg, BaseException):
        msg = msg.args[0] if len(msg.args) == 1 else str(msg)
    if isinstance(msg, M):
        return msg.tr(lang)
    msg = str(msg)
    return RU.get(msg, msg) if lang == "ru" else msg


def norm_lang(value) -> str:
    """'ru', 'ru-RU', 'RU' -> 'ru'; всё остальное -> 'en'."""
    return "ru" if str(value or "").strip().lower()[:2] == "ru" else "en"


# Множественное число: plural(3, "file", "ru") -> «3 файла».
PLURALS = {
    "file": ("file", "files", "файл", "файла", "файлов"),
    "folder": ("folder", "folders", "папка", "папки", "папок"),
    "day": ("day", "days", "день", "дня", "дней"),
}


def plural(n: int, key: str, lang: str = "en") -> str:
    f = PLURALS[key]
    if lang != "ru":
        return f"{n} {f[0] if n == 1 else f[1]}"
    n10, n100 = n % 10, n % 100
    word = f[2] if n10 == 1 and n100 != 11 else f[3] if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else f[4]
    return f"{n} {word}"


UNITS = {"en": ("B", "KB", "MB", "GB", "TB"), "ru": ("Б", "КБ", "МБ", "ГБ", "ТБ")}


def human_size(n, lang: str = "en") -> str:
    """3.4 MB / 3,4 МБ — для сообщений человеку."""
    if n is None:
        return "—"
    units = UNITS["ru" if lang == "ru" else "en"]
    if n < 1024:
        return f"{n} {units[0]}"
    v = n / 1024
    for unit in units[1:]:
        if v < 1024 or unit == units[-1]:
            s = f"{v:.1f}" if v < 10 else f"{v:.0f}"
            return (s.replace(".", ",") if lang == "ru" else s) + f" {unit}"
        v /= 1024
    return str(n)


# Русский перевод. Ключ — английский текст ровно как в коде; {0}, {1} — подстановки.
RU = {
    # общие ошибки
    "File or folder not found": "Файл или папка не найдены",
    "No access to the file on the server (check the owner: vaultctl.py fixperms)":
        "Нет доступа к файлу на сервере (проверьте владельца: vaultctl.py fixperms)",
    "The server disk is full": "На диске сервера закончилось место",
    "Bad request": "Неверный запрос",
    "Request from another site was rejected": "Запрос с чужого сайта отклонён",
    "You are not logged in": "Вы не вошли",
    "Permission denied": "Недостаточно прав",
    "Too many attempts, try again later": "Слишком много попыток, попробуйте позже",
    "The current password is wrong": "Текущий пароль неверный",
    "Wrong password": "Неверный пароль",
    "Two-factor authentication is off": "Двухфакторный вход выключен",
    "The setup took too long. Start again.": "Настройка заняла слишком много времени. Начните заново.",
    "Wrong code. Check that the time on your phone is set automatically.": "Неверный код. Проверьте, что время на телефоне устанавливается автоматически.",
    "Administrators always sign in with a code from the app": "Администраторы всегда входят с кодом из приложения",
    "You cannot reset your own two-factor authentication": "Свой двухфакторный вход так сбросить нельзя",
    "The storage is read-only": "Хранилище доступно только для чтения",
    "The Telegram bot is not set up on this server": "Telegram-бот на этом сервере не настроен",
    "Your account is not allowed to download files": "У вашего аккаунта нет права скачивать файлы",
    # файлы и папки
    "This is a folder": "Это папка",
    "The file is too large to preview ({0}) — download it": "Файл слишком большой для просмотра ({0}) — скачайте его",
    "This is not a text file — download it": "Это не текстовый файл — скачайте его",
    "Not a folder": "Это не папка",
    "Nothing selected": "Ничего не выбрано",
    "No name given": "Не указано имя",
    "This name is already taken": "Такое имя уже занято",
    "The name “{0}” is already taken": "Имя «{0}» уже занято",
    "This is a folder — it can only be deleted together with its contents":
        "Это папка — её можно удалить только вместе с содержимым",
    "A folder cannot be moved into itself": "Нельзя переместить папку внутрь неё самой",
    "Invalid name: {0}": "Недопустимое имя: {0}",
    "The name contains control or invisible characters": "В имени есть управляющие или невидимые символы",
    "Name cannot start with a dot: {0}": "Имя не может начинаться с точки: {0}",
    "Your folder /{0} was not found": "Ваша папка /{0} не найдена",
    "Your root folder itself cannot be changed": "Нельзя изменить саму вашу корневую папку",
    "“{0}” already exists and is not a folder": "«{0}» уже есть, и это не папка",
    "Too many files with this name": "Слишком много файлов с таким именем",
    # загрузка
    "Upload not found (it may have expired)": "Загрузка не найдена (возможно, устарела)",
    "Invalid file size": "Неверный размер файла",
    "The file is too large (limit {0})": "Файл слишком большой (максимум {0})",
    "Invalid file name": "Недопустимое имя файла",
    "Not enough free space on the server ({0} available)": "На сервере не хватает места (свободно {0})",
    "Content-Length header required": "Нужен заголовок Content-Length",
    "File chunk is too large": "Слишком большой фрагмент файла",
    "Offset mismatch": "Смещение не совпадает",
    "The chunk goes past the file size": "Фрагмент выходит за размер файла",
    "The chunk was not received completely": "Фрагмент получен не полностью",
    "The file was not uploaded completely": "Файл загружен не полностью",
    "The destination folder was deleted": "Папку, в которую шла загрузка, удалили",
    # пользователи
    "Nothing to change": "Нечего менять",
    "You cannot delete yourself": "Нельзя удалить самого себя",
    "Unknown permission “{0}” (use r, w, d, s, a)": "Неизвестное право «{0}» (используйте r, w, d, s, a)",
    "At least one permission is needed: “Download” (r) or “Upload” (w)":
        "Нужно хотя бы одно право: «Скачивание» (r) или «Загрузка» (w)",
    "The “Share” permission (s) also needs “Download” (r)": "Для права «Ссылки» (s) нужно и право «Скачивание» (r)",
    "Invalid user name: use letters a-z, digits and _ . - (up to 32 characters, starting with a letter)":
        "Недопустимый логин: латинские буквы a-z, цифры и _ . - (до 32 символов, начинается с буквы)",
    "Password is too short (at least {0} characters)": "Пароль слишком короткий (минимум {0} символов)",
    "Password is too long": "Пароль слишком длинный",
    "Invalid folder: {0}": "Недопустимая папка: {0}",
    "User “{0}” already exists": "Пользователь «{0}» уже существует",
    "No such user: “{0}”": "Пользователя «{0}» нет",
    "Cannot take admin rights from the last administrator": "Нельзя забрать права у последнего администратора",
    "Cannot delete the last administrator": "Нельзя удалить последнего администратора",
    # ссылки
    "Invalid expiry": "Неверный срок действия",
    "Invalid download limit": "Неверный лимит скачиваний",
    "Link not found": "Ссылка не найдена",
    "Link is no longer valid": "Ссылка недействительна",
    "ERROR: this link has expired or was disabled.": "ОШИБКА: срок действия ссылки истёк или её отключили.",
    "Ask the person who sent it to share the file again.": "Попросите того, кто её прислал, поделиться файлом ещё раз.",
    "folder · downloads as a .zip": "папка · скачивается архивом .zip",
    "{0} · file": "{0} · файл",
    # шифрование
    "The file cannot be decrypted: the encryption key is missing or wrong, or the file is damaged":
        "Файл не расшифровать: ключ шифрования потерян или не тот, либо файл повреждён",
    "The encryption key is not loaded": "Ключ шифрования не загружен",
    "The server is busy, try again in a minute": "Сервер занят, попробуйте через минуту",
    "Session not found": "Сеанс не найден",
    "Updating from the site is not set up on this server": "Обновление с сайта на этом сервере не настроено",
    "The update is already running": "Обновление уже идёт",
    "Too many downloads at once": "Слишком много скачиваний одновременно",
    "ERROR: too many downloads are running at the same time.": "ОШИБКА: одновременно идёт слишком много скачиваний.",
    "Wait until the other downloads finish and try again.": "Дождитесь, пока закончатся другие скачивания, и попробуйте снова.",
    "Too many uploads at once from your address": "С вашего адреса идёт слишком много загрузок одновременно",
    # передачи
    "Invalid size limit": "Неверный лимит размера",
    "Transfer not found": "Передача не найдена",
    "The transfer was started in another window": "Отправка начата в другом окне",
    "Files have already been sent with this link": "По этой ссылке файлы уже отправлены",
    "Choose from 1 to {0} files": "Выберите от 1 до {0} файлов",
    "Too much: {0} selected, the limit is {1}": "Слишком много: выбрано {0}, а можно не больше {1}",
    "Files are already being sent with this link from another window":
        "По этой ссылке уже идёт отправка из другого окна",
    "Not all files have been uploaded yet": "Ещё не все файлы загружены",
    "No files were sent": "Не отправлено ни одного файла",
    "Files": "Файлы",
    "{0} · {1} · available until {2}": "{0} · {1} · доступно до {2}",
    "files: {0}": "файлов: {0}",
    "folder · in the .zip": "папка · в архиве .zip",
    "Download": "Скачать",
    "Download all (.zip)": "Скачать всё (.zip)",
    # бот: передачи
    "The transfer has already been deleted": "Передачу уже удалили",
    "📨 Transfer #{0}: received {1}, {2}.": "📨 Передача №{0}: получено {1}, {2}.",
    "📨 Transfer <b>{0}</b>: received {1}, {2}.": "📨 Передача <b>{0}</b>: получено {1}, {2}.",
    "📂 Open folder": "📂 Открыть папку",
    "Download link: {0}": "Ссылка на скачивание: {0}",
    "🔗 Download page": "🔗 Страница скачивания",
    # бот: привязка и справка
    "👋 This is the bot of the <b>{0}</b> file vault.\n\nTo use it, link your account: open {1}, sign in and in the "
    "account menu (top right) choose <b>Telegram bot</b> → <b>Open Telegram</b>.\n\nYour Telegram ID: <code>{2}</code>":
        "👋 Это бот файлового хранилища <b>{0}</b>.\n\nЧтобы пользоваться им, привяжите аккаунт: откройте {1}, войдите "
        "и в меню аккаунта (справа вверху) выберите <b>Telegram-бот</b> → <b>Открыть Telegram</b>.\n\n"
        "Ваш Telegram ID: <code>{2}</code>",
    "the vault website": "сайт хранилища",
    "The account is not linked, see /start": "Аккаунт не привязан — см. /start",
    "Too many attempts. Wait 10 minutes.": "Слишком много попыток. Подождите 10 минут.",
    "⛔️ The link for linking has expired or has already been used.\nGet a new one on the website: account menu → Telegram bot.":
        "⛔️ Ссылка для привязки устарела или уже использована.\nПолучите новую на сайте: меню аккаунта → Telegram-бот.",
    "✅ Telegram is linked to the user <b>{0}</b> on <b>{1}</b>.": "✅ Telegram привязан к пользователю <b>{0}</b> на <b>{1}</b>.",
    "👋 Hi, <b>{0}</b>!": "👋 Привет, <b>{0}</b>!",
    "📂 My files": "📂 Мои файлы",
    "📤 <b>Upload:</b> just send a file, photo, video or voice message and it is saved to the vault (now to "
    "<code>{0}</code>). To keep a photo uncompressed, send it <i>as a file</i>.":
        "📤 <b>Загрузка:</b> просто пришлите файл, фото, видео или голосовое — оно сохранится в хранилище "
        "(сейчас в <code>{0}</code>). Чтобы фото не сжималось, отправляйте его <i>как файл</i>.",
    "📂 <b>Files:</b> /files shows folders and files as buttons. Photos and videos open right in the chat, other files "
    "can be downloaded or shared.":
        "📂 <b>Файлы:</b> /files — папки и файлы кнопками. Фото и видео открываются прямо в чате, "
        "остальные файлы можно скачать или поделиться ими.",
    "🔎 <b>Search:</b> type part of a file name.": "🔎 <b>Поиск:</b> напишите часть имени файла.",
    "🔗 <b>Link:</b> on a file card, “Share link”: anyone can open it without signing in.":
        "🔗 <b>Ссылка:</b> в карточке файла — «Поделиться ссылкой»: открыть её может кто угодно, вход не нужен.",
    "📨 <b>Transfer:</b> /transfer creates a link for someone without an account to send you files; /transfers lists them.":
        "📨 <b>Передача:</b> /transfer — ссылка, по которой человек без аккаунта пришлёт вам файлы; /transfers — список передач.",
    "/files — my files · /upload — where to save · /me — account · /unlink — unlink Telegram":
        "/files — мои файлы · /upload — куда сохранять · /me — аккаунт · /unlink — отвязать Telegram",
    "Telegram limits: send to the bot up to {0}, get from the bot up to {1}.":
        "Лимит Telegram: прислать боту до {0}, получить от бота до {1}.",
    # бот: меню команд
    "My files": "Мои файлы",
    "Where the files you send are saved": "Куда сохранять присланные файлы",
    "Find a file": "Найти файл",
    "New transfer: a link for sending you files": "Новая передача: ссылка, чтобы прислать вам файлы",
    "Transfers": "Передачи",
    "My account": "Мой аккаунт",
    "How to use the bot": "Как пользоваться",
    "Unlink Telegram": "Отвязать Telegram",
    # бот: аккаунт
    "download": "скачивание",
    "upload": "загрузка",
    "delete": "удаление",
    "links": "ссылки",
    "administrator (all permissions)": "администратор (все права)",
    "none": "нет",
    "👤 <b>{0}</b> on {1}\nPermissions: {2}\nVisible folder: <code>/{3}</code>\nFiles from Telegram are saved to: <code>{4}</code>":
        "👤 <b>{0}</b> на {1}\nПрава: {2}\nВидимая папка: <code>/{3}</code>\nФайлы из Telegram сохраняются в: <code>{4}</code>",
    "Telegram is unlinked. To use the bot again, link it on the website.":
        "Telegram отвязан. Чтобы снова пользоваться ботом, привяжите его на сайте.",
    "Your account is not allowed to upload files.": "У вашего аккаунта нет права загружать файлы.",
    "📥 Everything you send to the bot is saved to <code>{0}</code>.\nTo choose another folder, open it with /files and tap “📥 Save here”.":
        "📥 Всё, что вы присылаете боту, сохраняется в <code>{0}</code>.\n"
        "Чтобы выбрать другую папку, откройте её через /files и нажмите «📥 Сохранять сюда».",
    "📂 Choose a folder": "📂 Выбрать папку",
    # бот: поиск и папки
    "Type what to search for, for example <code>/search report</code>, or just send part of a name.":
        "Напишите, что искать: например <code>/search отчёт</code> — или просто отправьте часть имени.",
    "🔎 Nothing found for “{0}”.": "🔎 Ничего не найдено по запросу «{0}».",
    " (first 20 shown)": " (показаны первые 20)",
    "🔎 Found for “{0}”{1}:": "🔎 Найдено по «{0}»{1}:",
    "⚠️ Folder not found, showing the root.": "⚠️ Папка не найдена — показываю корень.",
    "🖼 Photos and videos ({0})": "🖼 Фото и видео ({0})",
    "⬆️ Up": "⬆️ Наверх",
    "📥 Save here": "📥 Сохранять сюда",
    "🔗 Folder": "🔗 Папка",
    "The folder is empty.": "Папка пуста.",
    "📥 Everything you send to the bot is saved here.": "📥 Сюда сохраняется всё, что вы присылаете боту.",
    "The menu is outdated, open /files again": "Меню устарело — откройте /files заново",
    "📥 Files are now saved to {0}": "📥 Теперь файлы сохраняются в {0}",
    "No permission to upload": "Нет права загрузки",
    # бот: файлы, фото и видео
    "⬇️ Download": "⬇️ Скачать",
    " (as a link)": " (ссылкой)",
    "⬇️ Original file": "⬇️ Оригинал файлом",
    "🔗 Share link": "🔗 Поделиться ссылкой",
    "🗑 Delete": "🗑 Удалить",
    "« Back": "« Назад",
    "Sending…": "Отправляю…",
    "No permission to download": "Нет права скачивания",
    "There are no photos or videos here": "Здесь нет фото и видео",
    "🖼 <b>{0}</b>: {1}–{2} of {3}": "🖼 <b>{0}</b>: {1}–{2} из {3}",
    "▶️ Next {0}": "▶️ Ещё {0}",
    "📦 <b>{0}</b> ({1}) is larger than the Telegram limit ({2}).\n\nDownload it with the link (valid for 1 day):\n{3}":
        "📦 <b>{0}</b> ({1}) больше лимита Telegram ({2}).\n\nСкачайте по ссылке (действует 1 день):\n{3}",
    "📦 <b>{0}</b> is larger than the Telegram limit ({1}).": "📦 <b>{0}</b> больше лимита Telegram ({1}).",
    "Download it on the website: {0}": "Скачайте его на сайте: {0}",
    "Download it on the website.": "Скачайте его на сайте.",
    # бот: ссылки и удаление
    "valid for 1 day": "действует 1 день",
    "valid for 7 days": "действует 7 дней",
    "valid for 30 days": "действует 30 дней",
    "one-time, valid for 7 days": "одноразовая, действует 7 дней",
    "no expiry": "бессрочная",
    "Your account is not allowed to share links": "У вашего аккаунта нет права делиться ссылками",
    "No permission to share links": "Нет права делиться ссылками",
    "1 day": "1 день",
    "7 days": "7 дней",
    "30 days": "30 дней",
    "One-time": "Одноразовая",
    "No expiry": "Бессрочная",
    "🔗 Link to <b>{0}</b>\nAnyone with it can download without signing in. How long should it work?":
        "🔗 Ссылка на <b>{0}</b>\nПо ней можно скачать без входа на сайт. Сколько она должна действовать?",
    "Link created": "Ссылка создана",
    "🔗 <b>{0}</b> — {1}. Open or forward the link; the download starts without signing in:\n{2}":
        "🔗 <b>{0}</b> — {1}. Откройте или перешлите ссылку — скачивание начнётся без входа:\n{2}",
    "No permission to delete": "Нет права удаления",
    "🗑 Delete the folder <b>{0}</b> with everything in it?\nThis cannot be undone.":
        "🗑 Удалить папку <b>{0}</b> со всем содержимым?\nЭто действие нельзя отменить.",
    "🗑 Delete the file <b>{0}</b>?\nThis cannot be undone.": "🗑 Удалить файл <b>{0}</b>?\nЭто действие нельзя отменить.",
    "Yes, delete": "Да, удалить",
    "Cancel": "Отмена",
    "Deleted": "Удалено",
    # бот: загрузка
    "📦 The file is larger than {0}: Telegram does not let bots download such files.":
        "📦 Файл больше {0} — Telegram не даёт ботам скачивать такие файлы.",
    "Upload it on the website: {0}": "Загрузите его через сайт: {0}",
    "Upload it on the website.": "Загрузите его через сайт.",
    "💾 Not enough space on the server ({0} free).": "💾 На сервере не хватает места (свободно {0}).",
    "⏳ Receiving <b>{0}</b> ({1})…": "⏳ Получаю <b>{0}</b> ({1})…",
    "❌ Could not save {0}: {1}": "❌ Не удалось сохранить {0}: {1}",
    "🔗 Link": "🔗 Ссылка",
    "(the name was taken, saved as “{0}”)": "(имя было занято — сохранено как «{0}»)",
    "✅ Saved: <code>{0}</code> · {1}": "✅ Сохранено: <code>{0}</code> · {1}",
    "⚠️ Error: {0}": "⚠️ Ошибка: {0}",
    # бот: передачи
    "Only an administrator can create transfers.": "Передачами может управлять только администратор.",
    "📨 <b>New transfer</b>": "📨 <b>Новая передача</b>",
    "The person opens the link, sends files once (no account needed) and gets a download link to pass on.":
        "Человек открывает ссылку, один раз отправляет файлы (аккаунт не нужен) и получает ссылку на скачивание, "
        "которую можно переслать.",
    "Label: {0}": "Подпись: {0}",
    "Size limit: {0}": "Лимит объёма: {0}",
    "Files are kept for: {0}": "Сколько хранить файлы: {0}",
    "{0} GB": "{0} ГБ",
    "No limit": "Без лимита",
    "Unlimited": "Безлимит",
    "up to {0}": "до {0}",
    "✏️ Label": "✏️ Подпись",
    "✅ Create link": "✅ Создать ссылку",
    "✏️ Send the label as a message, for example: <i>{0}</i>. It is shown in the list of transfers and in the notification.":
        "✏️ Пришлите подпись сообщением, например: <i>{0}</i>. Она видна в списке передач и в уведомлении.",
    "from Anna": "от Анны",
    "The menu is outdated, send /transfer again": "Меню устарело — отправьте /transfer заново",
    "Transfer #{0}": "Передача №{0}",
    "✅ <b>{0}</b>: the link for sending files is ready": "✅ <b>{0}</b>: ссылка для отправки файлов готова",
    "Forward it to the person. It works once, until {0}. Limit: {1}. The files are kept for {2} after they are sent.":
        "Перешлите её человеку. Она сработает один раз, до {0}. Лимит: {1}. После отправки файлы хранятся {2}.",
    "When the files arrive, I will message you here.": "Когда файлы придут, я напишу сюда.",
    "Add the website address in front of the link.": "Добавьте перед ссылкой адрес сайта.",
    "↗️ Send the link": "↗️ Переслать ссылку",
    "Send me files with this link": "Отправьте мне файлы по этой ссылке",
    "📨 All transfers": "📨 Все передачи",
    "📨 <b>Transfers</b>": "📨 <b>Передачи</b>",
    "📨 <b>Transfers</b>: {0}": "📨 <b>Передачи</b>: {0}",
    "No transfers yet. A transfer link lets someone without an account send you files once.":
        "Передач пока нет. По ссылке-передаче человек без аккаунта один раз присылает вам файлы.",
    "Tap a transfer to see its links or delete it.": "Нажмите на передачу, чтобы увидеть ссылки или удалить её.",
    "➕ New transfer": "➕ Новая передача",
    "Waiting for files": "Ждёт файлов",
    "Files are being sent…": "Идёт отправка…",
    "The link has expired": "Срок ссылки истёк",
    "Received {0} · {1}": "Получено: {0} · {1}",
    "Downloads: {0}": "Скачиваний: {0}",
    "The files will be deleted on {0}": "Файлы удалятся {0}",
    "Download link:": "Ссылка на скачивание:",
    "Link for sending (works once, until {0}):": "Ссылка для отправки (сработает один раз, до {0}):",
    "Created {0} by {1}": "Создана {0}, {1}",
    "🗑 Delete transfer “{0}”?": "🗑 Удалить передачу «{0}»?",
    "The download link stops working and the received files are deleted.":
        "Ссылка на скачивание перестанет работать, полученные файлы будут удалены.",
    "The link for sending stops working.": "Ссылка для отправки перестанет работать.",
    "Files are being sent with this link right now. Try again later or delete the transfer on the website.":
        "По этой ссылке прямо сейчас отправляют файлы. Попробуйте позже или удалите передачу на сайте.",
    "Transfer deleted": "Передача удалена",
}
