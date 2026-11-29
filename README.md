# quickfiles — приватное файлохранилище в стиле терминала Linux

Маленький сайт для своего VPS. Открываешь, вводишь логин и пароль и попадаешь в консоль в стиле Linux. Там можно скачивать и загружать файлы, создавать папки и управлять пользователями.

![screenshot](docs/screenshot.png)

- **Пользователи с разными правами**: только скачивание, только загрузка, загрузка + скачивание, полный доступ. Пользователя можно ограничить одной папкой.
- **Загрузка через сайт**: команда `upload`, загрузка целой папки (`upload -r`) или просто перетаскивание файлов в окно. Видны прогресс, скорость и оставшееся время. Большие файлы идут кусками по 8 МБ, при обрыве связи кусок повторяется автоматически.
- **Скачивание**: клик по файлу или `get`. Папка скачивается целиком как `.zip`. Если скачивание оборвётся, его можно докачать.
- Команды `ls`, `cd`, `find`, `tree`, `cat`, `mkdir`, `mv`, `rm`, автодополнение по **Tab**, история на **↑/↓**.
- Три темы: `theme default | matrix | amber`.

## Пользователи и права

Права задаются буквами:

| Буква | Что разрешает |
|---|---|
| `r` | смотреть и **скачивать** файлы |
| `w` | **загружать** файлы и создавать папки |
| `d` | **удалять**, переименовывать, перемещать, заменять файлы при загрузке |
| `a` | **администратор**: всё перечисленное + управление пользователями |

Примеры прямо в терминале на сайте (под администратором):

```
useradd -p r anna                 # только скачивание
useradd -p rw bob                 # скачивание и загрузка, удалять не может
useradd -p w -d inbox ivan        # только загрузка, видит лишь папку /inbox
useradd -p rwd -d shared/kate kate  # полный доступ, но только к /shared/kate
useradd -p a misha                # ещё один администратор

users                             # список: права, папки, последний вход
usermod -p r bob                  # отнять у bob право загрузки
usermod -d / ivan                 # открыть ivan все файлы
passwd bob                        # задать bob новый пароль (его сессии завершатся)
userdel anna                      # удалить пользователя (файлы остаются)
```

Каждый может сменить свой пароль командой `passwd`. Набор команд в `help` у каждого пользователя свой и зависит от его прав.

---

## Установка на Debian 13 (Docker)

**Что нужно заранее**

1. VPS с Debian 13 и доступом по SSH под root (или через `sudo`).
2. **Домен**, у которого A-запись указывает на IP сервера, например `files.example.com`. Подойдёт и бесплатный поддомен (DuckDNS и т. п.). Без домена сайт тоже заработает, но только по HTTP, без шифрования.
3. Открытые порты 80 и 443. На чистом Debian файрвола нет; если вы его включали, откройте эти порты.

**1. Docker и git**

```bash
apt update && apt install -y git curl python3
curl -fsSL https://get.docker.com | sh
```

**2. Скачать проект**

Если репозиторий публичный, ключи не нужны:

```bash
git clone https://github.com/iluxXOn/quickfiles.git /opt/quickfiles
cd /opt/quickfiles
```

Если репозиторий приватный, серверу нужен ключ только для чтения (deploy key):

```bash
ssh-keygen -t ed25519 -f ~/.ssh/quickfiles -N "" -C "vps deploy key"
cat ~/.ssh/quickfiles.pub
```

Скопируйте выведенную строку и добавьте её на GitHub: репозиторий → **Settings → Deploy keys → Add deploy key**. Галочку *Allow write access* не ставьте.

```bash
cat >> ~/.ssh/config <<'EOF'
Host github.com
    IdentityFile ~/.ssh/quickfiles
EOF
git clone git@github.com:iluxXOn/quickfiles.git /opt/quickfiles
cd /opt/quickfiles
```

**3. Настроить и запустить**

```bash
python3 vaultctl.py init        # спросит домен, имя и пароль администратора
docker compose up -d --build
```

Через минуту открывайте `https://ваш-домен`. Caddy сам получит сертификат Let's Encrypt и будет его продлевать.

> Сайт работает от имени того пользователя Linux, которому принадлежит папка `/opt/quickfiles` (обычно root). Файлы, загруженные через сайт и закачанные по `scp`, принадлежат одному и тому же пользователю, поэтому конфликтов прав не будет.

## Как загружать файлы

**Через сайт.** Команда `upload` или кнопка *upload* после входа откроет выбор файлов. `upload -r` загрузит целую папку со всей структурой. Ещё проще перетащить файлы или папки в окно браузера. Файлы попадают в текущую папку терминала. Если файл с таким именем уже есть, новый сохранится как `имя (1).ext`. Заменить существующий можно командой `upload -f`, для этого нужно право `d`.

**По SSH** (удобно для очень больших объёмов):

```bash
scp ~/Downloads/film.mkv root@IP_СЕРВЕРА:/opt/quickfiles/files/
rsync -avP ~/backup/ root@IP_СЕРВЕРА:/opt/quickfiles/files/backup/   # с докачкой
```

Если вы закачивали файлы под другим пользователем и сайт пишет `Permission denied`, выполните `python3 vaultctl.py fixperms`.

Скрытые файлы (имя начинается с точки) на сайте не видны, их нельзя скачать или загрузить.

## Команды терминала

| Команда | Что делает | Право |
|---|---|---|
| `ls`, `ls -l`, `ll` | список файлов | r или w |
| `cd папка`, `cd ..`, `cd -`, `cd ~` | перейти в папку | r или w |
| `find слово`, `tree`, `df` | поиск, дерево папок, свободное место | r или w |
| `get файл` / `get папка` / `get *.mp4` | скачать (папку — как zip) | r |
| `cat файл` | показать текстовый файл | r |
| `upload [-r] [-f] [папка]` | загрузить файлы (`-r` — папку целиком, `-f` — заменять) | w |
| `mkdir [-p] папка` | создать папку | w |
| `mv откуда куда` | переименовать / переместить | d |
| `rm файл`, `rm -r папка` | удалить (папку — с подтверждением) | d |
| `users`, `useradd`, `usermod`, `userdel` | управление пользователями | a |
| `passwd`, `theme`, `history`, `clear`, `logout` | пароль, тема, история, очистка экрана, выход | все |

Сочетания клавиш: **Tab** — дополнение имён, **↑/↓** — история, **Ctrl+C** — отменить команду или загрузку, **Ctrl+L** — очистить экран. Работают цепочки вида `mkdir docs && cd docs`.

## Управление с сервера

Если забыли пароль или хочется работать из SSH, есть те же команды в консольной утилите:

```bash
cd /opt/quickfiles
python3 vaultctl.py users
python3 vaultctl.py passwd admin               # сбросить забытый пароль
python3 vaultctl.py useradd -p rw bob
python3 vaultctl.py usermod -p r -d photos bob
python3 vaultctl.py userdel bob
```

Перезапуск после этих команд не нужен.

## Обслуживание

```bash
cd /opt/quickfiles
git pull && docker compose up -d --build     # обновиться до новой версии
docker compose logs -f vault                 # журнал: входы, загрузки, удаления
docker compose logs vault | grep "login failed"
docker compose down                          # остановить
```

**Резервная копия.** Всё важное лежит в двух папках: `files/` (ваши файлы) и `data/` (пользователи). Плюс файл `.env` с настройками.

## Настройки (`.env`)

`vaultctl.py init` заполняет файл сам. Остальные параметры можно дописать вручную, после этого выполните `docker compose up -d`.

| Переменная | По умолчанию | Описание |
|---|---|---|
| `DOMAIN` | — | домен сайта (`:80` означает работу без домена, по HTTP) |
| `VAULT_HOSTNAME` | `vault` | имя в приглашении `admin@vault:~#` |
| `VAULT_SESSION_HOURS` | `12` | сколько часов действует вход |
| `VAULT_MAX_FAILS` | `5` | сколько неудачных попыток входа допускается с одного IP |
| `VAULT_LOCK_MINUTES` | `15` | на сколько минут после этого блокируется IP |
| `VAULT_MAX_UPLOAD_GB` | `0` | максимальный размер одного загружаемого файла (`0` — без ограничения) |
| `VAULT_MIN_FREE_GB` | `1` | сколько места на диске всегда оставлять свободным |
| `VAULT_SHOW_HIDDEN` | `0` | `1` — показывать файлы, имя которых начинается с точки |

## Безопасность

- Пароли хранятся только как хеши **scrypt** в `data/vault.db` (права `600`).
- **5 неверных паролей** с одного IP → блокировка на 15 минут. Все неудачные попытки пишутся в журнал.
- Права проверяются на сервере при каждом запросе. Если отнять право или удалить пользователя, это срабатывает сразу. Смена пароля завершает все сессии этого пользователя.
- Последнего администратора нельзя удалить или лишить прав.
- Выйти за пределы своей папки нельзя: пути с `..`, скрытые файлы и симлинки, ведущие наружу, блокируются. `rm` удаляет сам симлинк, а не то, на что он указывает.
- Контейнер запускается с файловой системой только для чтения и без Linux-capabilities. Писать он может только в `files/` и `data/`.
- HTTPS через Caddy. Cookie с флагами `HttpOnly`, `Secure`, `SameSite=Strict`, плюс отдельная защита от CSRF. Строгий CSP: внешних скриптов и CDN нет. Индексация сайта поисковиками запрещена.
- В журнал пишется, кто, что и когда загрузил, скачал или удалил.

---

## Без Docker (systemd + Caddy, Debian 13)

```bash
apt install -y git python3-venv caddy
useradd --system --home /opt/quickfiles --shell /usr/sbin/nologin vault
git clone https://github.com/iluxXOn/quickfiles.git /opt/quickfiles   # для приватного — deploy key, см. выше
chown -R vault:vault /opt/quickfiles     # сайт будет работать от пользователя vault
git config --global --add safe.directory /opt/quickfiles   # чтобы root мог делать git pull

cd /opt/quickfiles
python3 -m venv venv && venv/bin/pip install -r requirements.txt
python3 vaultctl.py init

cp deploy/vault.service /etc/systemd/system/quickfiles.service
systemctl daemon-reload && systemctl enable --now quickfiles

cp deploy/Caddyfile /etc/caddy/Caddyfile   # заменить files.example.com на свой домен
systemctl reload caddy
```

Журнал: `journalctl -u quickfiles -f`. Файлы по `scp` в этом варианте закачивайте в `/opt/quickfiles/files`, а затем выполните `python3 vaultctl.py fixperms`.

## Проверить у себя на компьютере

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
python3 vaultctl.py init        # на вопрос о домене просто нажмите Enter
venv/bin/python app.py          # откройте http://127.0.0.1:8000
```
