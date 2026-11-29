# vault — приватное файлохранилище в стиле терминала

Маленький сайт для своего VPS. Открываешь, вводишь пароль, видишь консоль в стиле Linux и скачиваешь файлы, которые заранее загрузил на сервер.

![screenshot](docs/screenshot.png)

- Вход по одному паролю, как в `login`: символы не отображаются.
- Команды `ls`, `cd`, `get`, `cat`, `find`, `tree`, автодополнение по **Tab**, история на **↑/↓**.
- Файлы и папки кликабельны, поэтому с телефона можно обойтись без клавиатуры.
- Папка скачивается целиком как `.zip`, архив собирается «на лету».
- Обрыв при скачивании большого файла можно докачать (поддерживается HTTP Range).
- Три темы: `theme default | matrix | amber`.

## Что внутри

```
app.py              сервер (Flask), ~450 строк
vaultctl.py         настройка: пароль, ключ, домен -> .env
static/             интерфейс терминала (HTML/CSS/JS без внешних зависимостей)
files/              СЮДА кладёте свои файлы
Dockerfile, docker-compose.yml, Caddyfile   запуск в Docker с автоматическим HTTPS
deploy/             вариант без Docker (systemd + Caddy)
```

---

## Установка на VPS через Docker (рекомендуется)

**Что нужно заранее**

1. VPS с Linux (Ubuntu или Debian).
2. Docker. Если его нет: `curl -fsSL https://get.docker.com | sh`.
3. **Домен**, у которого A-запись указывает на IP сервера, например `files.example.com`. Подойдёт и бесплатный поддомен (DuckDNS и т. п.). Без домена сайт тоже заработает, но только по HTTP, то есть без шифрования.
4. Открытые порты 80 и 443 (`ufw allow 80,443/tcp`, если включён ufw).

**Шаги**

```bash
# 1. С компьютера скопировать архив на сервер
scp vault.tar.gz root@IP_СЕРВЕРА:/opt/

# 2. На сервере распаковать
ssh root@IP_СЕРВЕРА
cd /opt && tar xzf vault.tar.gz && cd vault

# 3. Настроить: спросит домен и пароль
python3 vaultctl.py init

# 4. Запустить
docker compose up -d --build
```

Через минуту открывайте `https://ваш-домен`. Caddy сам получит сертификат Let's Encrypt и будет его продлевать.

## Как загружать файлы

Файлы просто кладутся в папку `/opt/vault/files` на сервере. Перезапускать ничего не нужно, на сайте они появляются сразу.

```bash
# один файл
scp ~/Downloads/film.mkv root@IP_СЕРВЕРА:/opt/vault/files/

# папку целиком, с докачкой при обрыве связи
rsync -avP ~/backup/ root@IP_СЕРВЕРА:/opt/vault/files/backup/
```

С Windows удобно работать через **WinSCP** или **FileZilla** (протокол SFTP, папка `/opt/vault/files`).

> Файлы должны быть доступны на чтение всем пользователям. Обычно так и есть, но если какой-то файл не скачивается с ошибкой `Permission denied`, выполните `chmod -R a+rX /opt/vault/files`.

Скрытые файлы и папки (имя начинается с точки) на сайте не видны и не скачиваются.

## Команды терминала

| Команда | Что делает |
|---|---|
| `ls`, `ls -l`, `ll` | список файлов (`-l` добавляет размеры и даты) |
| `cd папка`, `cd ..`, `cd -`, `cd ~` | перейти в папку |
| `get файл` (или `download`, `wget`) | скачать; `get папка` скачает zip; работают шаблоны: `get *.mp4` |
| `cat файл` | показать текстовый файл (до 512 КБ) |
| `find слово` | поиск по именам во всех подпапках |
| `tree`, `tree -L 2 папка` | дерево папок |
| `theme matrix` | сменить тему (`default`, `matrix`, `amber`) |
| `history`, `clear` | история команд, очистка экрана (Ctrl+L) |
| `logout` (или `exit`) | выйти |

Ещё работают **Tab** (дополнение имён), **↑/↓** (история), **Ctrl+C**, **Ctrl+U**, **Ctrl+W**, цепочки вида `cd docs && ls`. Если кликнуть по файлу, начнётся скачивание, если по папке — откроется её содержимое.

## Обслуживание

```bash
cd /opt/vault

# сменить пароль (все открытые сессии сбросятся)
python3 vaultctl.py passwd
docker compose up -d --force-recreate vault

# логи (в том числе неудачные попытки входа)
docker compose logs -f vault
docker compose logs vault | grep "login failed"

# после обновления кода
docker compose up -d --build

# остановить
docker compose down
```

## Настройки (`.env`)

`vaultctl.py init` заполняет файл сам. Остальные параметры можно дописать вручную, после этого нужно выполнить `docker compose up -d --force-recreate`.

| Переменная | По умолчанию | Описание |
|---|---|---|
| `DOMAIN` | — | домен сайта (`:80` означает работу без домена, по HTTP) |
| `VAULT_HOSTNAME` | `vault` | имя в приглашении `guest@vault:~$` |
| `VAULT_USER` | `guest` | имя пользователя в приглашении |
| `VAULT_SESSION_HOURS` | `12` | сколько часов действует вход |
| `VAULT_MAX_FAILS` | `5` | сколько неудачных попыток подряд допускается с одного IP |
| `VAULT_LOCK_MINUTES` | `15` | на сколько минут блокируется IP после этого |
| `VAULT_SHOW_HIDDEN` | `0` | `1` — показывать файлы, имя которых начинается с точки |

## Безопасность

- Пароль хранится только в виде хеша **scrypt**. Секретный ключ сессий генерируется случайно.
- **5 неверных паролей** с одного IP → блокировка на 15 минут. Все неудачные попытки пишутся в лог.
- Приложение видит папку с файлами **только на чтение** и работает не от root. Выйти за пределы папки нельзя: пути с `..`, скрытые файлы и симлинки, ведущие наружу, блокируются.
- HTTPS через Caddy. Cookie с флагами `HttpOnly`, `Secure`, `SameSite=Strict`. Строгий CSP: внешних скриптов и CDN нет. Поисковикам индексировать сайт запрещено.
- Используйте длинный пароль, например фразу из 4–5 случайных слов.

---

## Без Docker (systemd + Caddy)

```bash
apt install -y python3-venv caddy          # если caddy нет в репозитории — caddyserver.com/docs/install
useradd --system --home /opt/vault --shell /usr/sbin/nologin vault

cd /opt/vault
python3 -m venv venv && venv/bin/pip install -r requirements.txt
python3 vaultctl.py init

cp deploy/vault.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now vault

cp deploy/Caddyfile /etc/caddy/Caddyfile   # заменить files.example.com на свой домен
systemctl reload caddy
```

Логи: `journalctl -u vault -f`. После смены пароля: `systemctl restart vault`.

## Проверить у себя на компьютере

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
python3 vaultctl.py init        # на вопрос о домене просто нажмите Enter
venv/bin/python app.py          # откройте http://127.0.0.1:8000
```
