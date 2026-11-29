#!/usr/bin/env python3
"""vault — утилита настройки. Использует только стандартную библиотеку Python,
поэтому её можно запускать прямо на сервере, без установки зависимостей.

  python3 vaultctl.py init     первичная настройка: домен, пароль, секретный ключ -> .env
  python3 vaultctl.py passwd   сменить пароль (все открытые сессии станут недействительны)
  python3 vaultctl.py hash     просто вывести хеш пароля (для ручной настройки)

Если stdin не терминал, пароль читается одной строкой из stdin:
  echo 'my-password' | python3 vaultctl.py passwd
"""
import getpass
import hashlib
import hmac
import os
import secrets
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

# Параметры scrypt: ~16 МБ памяти на одну проверку пароля.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
MIN_PASSWORD_LEN = 8


# ---------------------------------------------------------------- пароли --

def hash_password(password: str) -> str:
    """Формат без символа '$', чтобы значение безопасно жило в .env
    (docker compose и systemd его не интерполируют)."""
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
    """Обновляет ключи на месте, сохраняя комментарии и порядок строк."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = ["# vault — настройки. Создано vaultctl.py. Не публикуйте этот файл."]
    pending = dict(updates)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in pending:
            lines[i] = f"{key}={pending.pop(key)}"
    lines += [f"{k}={v}" for k, v in pending.items()]
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def load_env_into_os(path: Path = ENV_FILE) -> None:
    """Подхватывает .env при запуске без docker/systemd. Уже заданные переменные важнее."""
    for key, value in read_env(path).items():
        os.environ.setdefault(key, value)


# ------------------------------------------------------------------- CLI --

def ask_password() -> str:
    if not sys.stdin.isatty():
        pw = sys.stdin.readline().rstrip("\r\n")
        if len(pw) < MIN_PASSWORD_LEN:
            sys.exit(f"Пароль слишком короткий (минимум {MIN_PASSWORD_LEN} символов).")
        return pw
    while True:
        pw = getpass.getpass("Новый пароль: ")
        if len(pw) < MIN_PASSWORD_LEN:
            print(f"  Минимум {MIN_PASSWORD_LEN} символов. Лучше 14+ или фраза из нескольких слов.")
            continue
        if getpass.getpass("Повторите пароль: ") != pw:
            print("  Пароли не совпадают, ещё раз.")
            continue
        if len(pw) < 12:
            print("  (Пароль короче 12 символов — сработает, но лучше длиннее.)")
        return pw


def cmd_init(args: list) -> None:
    env = read_env()
    domain = None
    if "--domain" in args:
        i = args.index("--domain")
        domain = args[i + 1] if i + 1 < len(args) else ""
    if env.get("VAULT_PASSWORD_HASH") and sys.stdin.isatty():
        if input("Уже настроено. Перезаписать домен и пароль? [y/N] ").strip().lower() not in ("y", "yes", "д", "да"):
            return
    if domain is None:
        if sys.stdin.isatty():
            current = env.get("DOMAIN", "")
            hint = f" [{current}]" if current and current != ":80" else ""
            domain = input(f"Домен сайта, например files.example.com (Enter — без домена){hint}: ").strip() or (
                current if current != ":80" else "")
        else:
            domain = env.get("DOMAIN", "")
    domain = domain.removeprefix("https://").removeprefix("http://").strip("/")

    password = ask_password()
    https = bool(domain) and domain != ":80"
    write_env({
        "DOMAIN": domain if https else ":80",
        "VAULT_SECRET_KEY": env.get("VAULT_SECRET_KEY") or secrets.token_hex(32),
        "VAULT_PASSWORD_HASH": hash_password(password),
        "VAULT_COOKIE_SECURE": "1" if https else "0",
        "VAULT_TRUST_PROXY": env.get("VAULT_TRUST_PROXY", "1"),
    })
    (BASE_DIR / "files").mkdir(exist_ok=True)
    print(f"\nГотово: настройки записаны в {ENV_FILE}")
    if https:
        print(f"Сайт будет доступен по адресу https://{domain}")
    else:
        print("ВНИМАНИЕ: без домена сайт работает по HTTP — пароль идёт по сети открытым текстом.\n"
              "Для нормального HTTPS привяжите домен (A-запись на IP сервера) и запустите init ещё раз.")


def cmd_passwd(_args: list) -> None:
    if not read_env().get("VAULT_SECRET_KEY"):
        sys.exit("Сначала выполните: python3 vaultctl.py init")
    write_env({"VAULT_PASSWORD_HASH": hash_password(ask_password())})
    print("Пароль изменён. Перезапустите сервис, чтобы он подхватил новый пароль:\n"
          "  docker compose up -d --force-recreate vault     # или: systemctl restart vault")


def cmd_hash(_args: list) -> None:
    print(hash_password(ask_password()))


def main() -> None:
    commands = {"init": cmd_init, "passwd": cmd_passwd, "hash": cmd_hash}
    if len(sys.argv) < 2 or sys.argv[1] not in commands:
        print(__doc__.strip())
        sys.exit(1)
    commands[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    main()
