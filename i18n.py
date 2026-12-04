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
}
