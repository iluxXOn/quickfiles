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
}
