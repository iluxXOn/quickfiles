#!/usr/bin/env bash
# quickfiles — установка и настройка на сервере (Debian 13/12, Ubuntu 22.04+).
#
#   git clone https://github.com/iluxXOn/quickfiles.git /opt/quickfiles
#   cd /opt/quickfiles && sudo ./install.sh
#
# Скрипт по шагам: ставит Docker, настраивает домен и HTTPS-сертификат (Caddy + Let's Encrypt),
# создаёт администратора, подключает Telegram-бота и запускает всё в Docker.
# Запускать можно повторно — уже сделанные настройки он предложит оставить.

set -Eeuo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PROJECT_DIR="$(pwd)"

# ------------------------------------------------------------------ вывод --
if [[ -t 1 ]]; then
  B=$'\e[1m'; DIM=$'\e[2m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; C=$'\e[36m'; N=$'\e[0m'
else
  B=""; DIM=""; G=""; Y=""; R=""; C=""; N=""
fi
STEP=0
step() { STEP=$((STEP + 1)); printf '\n%s━━ Шаг %d. %s %s\n' "$B$C" "$STEP" "$1" "$N"; }
info() { printf '%s\n' "$*"; }
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s!%s %s\n' "$Y" "$N" "$*"; }
fail() { printf '%s✗ %s%s\n' "$R" "$*" "$N" >&2; exit 1; }
hint() { printf '%s%s%s\n' "$DIM" "$*" "$N"; }
trap 'fail "Ошибка в строке $LINENO. Исправьте причину и запустите ./install.sh ещё раз — уже сделанное повторно не сломается."' ERR

# ask VAR "Вопрос" "по умолчанию"
ask() {
  local __var=$1 __q=$2 __def=${3-} __ans
  if [[ -n $__def ]]; then read -r -p "$__q [$__def]: " __ans || true; else read -r -p "$__q: " __ans || true; fi
  printf -v "$__var" '%s' "${__ans:-$__def}"
}
# ask_secret VAR "Вопрос" — ввод не отображается
ask_secret() {
  local __var=$1 __q=$2 __ans
  read -r -s -p "$__q: " __ans || true; echo
  printf -v "$__var" '%s' "$__ans"
}
# yesno "Вопрос" y|n — код возврата 0 = да
yesno() {
  local q=$1 def=${2:-n} ans hint_yn="[y/N]"
  [[ $def == y ]] && hint_yn="[Y/n]"
  while true; do
    read -r -p "$q $hint_yn " ans || true
    ans=${ans:-$def}
    case ${ans,,} in y|yes|д|да) return 0 ;; n|no|н|нет) return 1 ;; esac
  done
}
envget() { python3 - "$1" <<'PY'
import sys, vaultctl
print(vaultctl.read_env().get(sys.argv[1], ""))
PY
}
envset() { python3 vaultctl.py config "$@"; }           # несекретные значения
envset_secret() { printf '%s\n' "$@" | python3 vaultctl.py config -; }   # секреты — через stdin

compose() { docker compose "$@"; }

# ---------------------------------------------------------------- проверки --
[[ $EUID -eq 0 ]] || fail "Запустите от root: sudo ./install.sh"
[[ -f docker-compose.yml && -f vaultctl.py ]] || fail "Запускайте скрипт из папки проекта (там, где docker-compose.yml)."
if [[ -r /etc/os-release ]]; then . /etc/os-release; else ID=unknown; fi
printf '%squickfiles%s — установка на %s\n' "$B" "$N" "${PRETTY_NAME:-Linux}"
[[ ${ID:-} == debian || ${ID:-} == ubuntu || ${ID_LIKE:-} == *debian* ]] || warn "Скрипт проверялся на Debian/Ubuntu. На другой системе возможны отличия."

# ================================================================ пакеты --
step "Системные пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates git python3 python3-cryptography iproute2 qrencode >/dev/null
ok "curl, git, python3, qrencode установлены"

# ================================================================ docker --
step "Docker"
if ! command -v docker >/dev/null 2>&1; then
  info "Ставлю Docker из официального репозитория (get.docker.com)…"
  curl -fsSL https://get.docker.com | sh >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 || true
docker compose version >/dev/null 2>&1 || fail "Нет docker compose. Установите пакет docker-compose-plugin и запустите скрипт снова."
ok "$(docker --version | cut -d, -f1), $(docker compose version --short 2>/dev/null | sed 's/^/compose /')"

# ================================================================ домен --
step "Домен и HTTPS-сертификат"
detect_ip() {
  local ip=""
  ip=$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)
  if [[ ! $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="src") print $(i+1)}')
  fi
  printf '%s' "$ip"
}
PUBLIC_IP=$(detect_ip)
[[ -n $PUBLIC_IP ]] && ok "Внешний IP сервера: $B$PUBLIC_IP$N" || warn "Не удалось определить внешний IP сервера."

CUR_DOMAIN=$(envget DOMAIN)
[[ $CUR_DOMAIN == ":80" ]] && CUR_DOMAIN=""
DOMAIN_SET=0
if [[ -n $CUR_DOMAIN ]] && ! yesno "Сейчас настроен домен $B$CUR_DOMAIN$N. Изменить?" n; then
  DOMAIN=$CUR_DOMAIN; DOMAIN_SET=1
fi
if [[ $DOMAIN_SET -eq 0 ]]; then
  cat <<EOF

Для HTTPS нужен домен (или поддомен), который указывает на этот сервер.
  1. У регистратора домена (или в Cloudflare / бесплатном DuckDNS) создайте ${B}A-запись${N}:
       имя:     files            (получится files.ваш-домен.ru; можно и сам домен)
       значение: ${B}${PUBLIC_IP:-IP вашего сервера}${N}
  2. Если есть AAAA-запись (IPv6) на другой сервер — удалите её.
  3. В Cloudflare включите режим «DNS only» (серое облако), хотя бы на время получения сертификата.
Сертификат Let's Encrypt Caddy получит и будет продлевать сам — ничего настраивать не нужно.
Без домена сайт тоже заработает, но по HTTP (без шифрования) — только для проверки.

EOF
  while true; do
    ask DOMAIN "Домен (Enter — без домена)" "$CUR_DOMAIN"
    DOMAIN=${DOMAIN#http://}; DOMAIN=${DOMAIN#https://}; DOMAIN=${DOMAIN%%/*}; DOMAIN=${DOMAIN,,}
    [[ -z $DOMAIN ]] && break
    if [[ ! $DOMAIN =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]]; then warn "Это не похоже на домен: $DOMAIN"; continue; fi
    break
  done
fi

check_dns() {
  local resolved v6
  resolved=$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ')
  v6=$(getent ahostsv6 "$DOMAIN" 2>/dev/null | awk '$1 !~ /^::ffff:/ {print $1}' | sort -u | tr '\n' ' ')
  if [[ -z $resolved ]]; then warn "$DOMAIN пока не находится в DNS."; return 1; fi
  if [[ -n $PUBLIC_IP && " $resolved " != *" $PUBLIC_IP "* ]]; then
    warn "$DOMAIN указывает на ${resolved% }, а IP сервера — $PUBLIC_IP."
    hint "  Если это Cloudflare с оранжевым облаком — переключите на «DNS only» или продолжайте как есть."
    return 1
  fi
  ok "$DOMAIN → ${resolved% }"
  [[ -n $v6 ]] && warn "У домена есть IPv6 (AAAA: ${v6% }). Если это не этот сервер — удалите AAAA-запись, иначе сертификат может не выдаться."
  return 0
}
if [[ -n $DOMAIN ]]; then
  until check_dns; do
    hint "DNS обновляется от минуты до пары часов."
    read -r -p "Enter — проверить ещё раз, c — продолжить всё равно, n — без домена: " a || true
    case ${a,,} in c) break ;; n) DOMAIN=""; break ;; *) sleep 2 ;; esac
  done
fi

if [[ -n $DOMAIN ]]; then
  SITE_URL="https://$DOMAIN"
  envset "DOMAIN=$DOMAIN" "VAULT_COOKIE_SECURE=1" "VAULT_PUBLIC_URL=$SITE_URL"
else
  SITE_URL="http://${PUBLIC_IP:-IP-сервера}"
  envset "DOMAIN=:80" "VAULT_COOKIE_SECURE=0" "VAULT_PUBLIC_URL=$SITE_URL"
  warn "Без домена: сайт будет по адресу $SITE_URL, пароли пойдут по сети без шифрования."
fi

# порты 80/443 должны быть свободны — их займёт Caddy
BUSY=$(ss -ltnpH '( sport = :80 or sport = :443 )' 2>/dev/null | grep -v docker-proxy || true)
if [[ -n $BUSY ]]; then
  warn "Порты 80/443 уже заняты другой программой:"
  printf '%s\n' "$BUSY" | sed 's/^/    /'
  for svc in nginx apache2 caddy lighttpd; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
      if yesno "Остановить и отключить $svc (иначе HTTPS не заработает)?" y; then
        systemctl disable --now "$svc" >/dev/null 2>&1 && ok "$svc остановлен"
      fi
    fi
  done
fi
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null && ufw allow 443/udp >/dev/null
  ok "Файрвол ufw: открыты порты 80 и 443"
fi
hint "Если у хостинга есть свой файрвол в панели управления — откройте там порты 80 и 443 (TCP)."

# ======================================================== администратор --
step "Администратор сайта"
if [[ -f data/vault.db ]] && [[ -n $(envget VAULT_SECRET_KEY) ]]; then
  ok "Хранилище уже настроено. Пользователи:"
  python3 vaultctl.py users | sed 's/^/    /'
  ADMIN=$(python3 - <<'PY'
import vaultctl
con = vaultctl.open_db(create=True)
row = con.execute("SELECT name FROM users WHERE perms LIKE '%a%' ORDER BY id LIMIT 1").fetchone()
print(row[0] if row else "")
PY
)
  if yesno "Задать новый пароль администратору ${ADMIN:-admin}?" n; then
    python3 vaultctl.py passwd "${ADMIN:-admin}"
  fi
else
  ask ADMIN "Имя администратора (латиница)" "admin"
  python3 vaultctl.py init --domain "${DOMAIN}" --admin "$ADMIN"
  # init записывает DOMAIN и cookie-настройки — вернём адрес для ссылок
  envset "VAULT_PUBLIC_URL=$SITE_URL"
fi

# ======================================================== Telegram-бот --
step "Telegram-бот (загрузка и скачивание файлов через Telegram)"
PROFILES=""
CUR_TOKEN=$(envget TG_BOT_TOKEN)
CUR_LOCAL=$(envget TG_LOCAL)
BOT_USER=$(python3 -c 'import vaultctl; print(vaultctl.bot_username(vaultctl.open_db(create=True)) or "")' 2>/dev/null || true)
SETUP_BOT=0
if [[ -n $CUR_TOKEN ]]; then
  info "Бот уже подключён: @${BOT_USER:-?} ($([[ $CUR_LOCAL == 1 ]] && echo 'файлы до 2 ГБ' || echo 'файлы до 20/50 МБ'))."
  if yesno "Перенастроить бота?" n; then SETUP_BOT=1; else
    PROFILES="bot"; [[ $CUR_LOCAL == 1 ]] && PROFILES="bot,tgapi"
  fi
elif yesno "Подключить Telegram-бота?" y; then
  SETUP_BOT=1
fi

tg_get() {  # tg_get TOKEN METHOD — запрос к api.telegram.org без токена в списке процессов
  curl -sS --max-time 15 -K - <<<"url = \"https://api.telegram.org/bot$1/$2\"" 2>/dev/null || true
}
json_field() { python3 -c 'import json,sys
try:
    d = json.load(sys.stdin); r = d.get("result")
    print(r.get(sys.argv[1], "") if d.get("ok") and isinstance(r, dict) else ("ERROR: " + d.get("description", "")))
except Exception as e:
    print("ERROR: no answer from Telegram")' "$1"; }

if [[ $SETUP_BOT -eq 1 ]]; then
  cat <<EOF

${B}Создайте бота (1 минута):${N}
  1. Откройте в Telegram ${B}@BotFather${N} → https://t.me/BotFather
  2. Отправьте ${B}/newbot${N}
  3. Введите название (например: Мои файлы) и имя пользователя бота, оканчивающееся на «bot»
     (например: ${B}my_files_vault_bot${N})
  4. BotFather пришлёт ${B}токен${N} вида 123456789:AAH…  — скопируйте его сюда.
  ${DIM}Токен — это пароль бота: никому его не показывайте.${N}

EOF
  while true; do
    ask_secret TOKEN "Токен бота (ввод скрыт)"
    if [[ ! $TOKEN =~ ^[0-9]{5,}:[A-Za-z0-9_-]{30,}$ ]]; then warn "Не похоже на токен (ожидается 123456789:AAH…)."; continue; fi
    BOT_USER=$(tg_get "$TOKEN" getMe | json_field username)
    if [[ $BOT_USER == ERROR:* || -z $BOT_USER ]]; then
      warn "Telegram не принял токен: ${BOT_USER#ERROR: }"
      if yesno "Сохранить токен всё равно (например, если Telegram недоступен с сервера)?" n; then BOT_USER=""; break; fi
      continue
    fi
    ok "Бот найден: @$BOT_USER"
    break
  done

  cat <<EOF

${B}Размер файлов.${N} Через обычный api.telegram.org бот может получить файл до ${B}20 МБ${N}
и отправить до ${B}50 МБ${N}. Чтобы работать с файлами до ${B}2 ГБ${N}, рядом запускается свой
Bot API сервер (тоже в Docker). Для него нужны api_id и api_hash вашего Telegram-аккаунта:
  1. Откройте ${B}https://my.telegram.org${N} и войдите по номеру телефона
  2. Раздел ${B}API development tools${N} → заполните форму (название любое, платформа Other)
  3. Скопируйте ${B}App api_id${N} (число) и ${B}App api_hash${N} (32 символа)
${DIM}Бóльшие файлы бот всё равно отдаст — ссылкой на скачивание с сайта.${N}

EOF
  if yesno "Включить файлы до 2 ГБ (свой Bot API сервер)?" y; then
    while true; do
      ask API_ID "api_id" "$(envget TG_API_ID)"
      [[ $API_ID =~ ^[0-9]{3,12}$ ]] && break
      warn "api_id — это число."
    done
    while true; do
      ask_secret API_HASH "api_hash (ввод скрыт)"
      [[ -z $API_HASH && -n $(envget TG_API_HASH) ]] && API_HASH=$(envget TG_API_HASH) && break
      [[ $API_HASH =~ ^[0-9a-fA-F]{32}$ ]] && break
      warn "api_hash — 32 символа 0-9 и a-f."
    done
    if [[ $CUR_LOCAL != 1 ]]; then
      # Telegram требует «выйти» из api.telegram.org перед запуском бота на своём сервере
      tg_get "$TOKEN" logOut >/dev/null
      hint "Бот переключён на свой Bot API сервер (вернуться на api.telegram.org можно не раньше чем через 10 минут)."
    fi
    envset_secret "TG_BOT_TOKEN=$TOKEN" "TG_API_HASH=$API_HASH"
    envset "TG_BOT_USERNAME=$BOT_USER" "TG_API_ID=$API_ID" "TG_API_URL=http://tgapi:8081" "TG_LOCAL=1"
    PROFILES="bot,tgapi"
  else
    if [[ $CUR_LOCAL == 1 ]]; then
      warn "Возврат с локального Bot API сервера на api.telegram.org может занять до 10 минут."
    fi
    envset_secret "TG_BOT_TOKEN=$TOKEN"
    envset "TG_BOT_USERNAME=$BOT_USER" "TG_API_ID=" "TG_API_HASH=" "TG_API_URL=" "TG_LOCAL="
    PROFILES="bot"
  fi
fi
envset "COMPOSE_PROFILES=$PROFILES"
[[ -n $PROFILES ]] && ok "Сервисы: сайт, Caddy, $PROFILES" || ok "Сервисы: сайт и Caddy (без бота)"

# ================================================== обновление с сайта --
step "Кнопка «Обновить» на сайте"
# Сайт не получает доступа к Docker: он только оставляет файл-запрос в data/, а проверку
# и обновление делает помощник от root, которого запускает systemd.
if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then
  warn "systemd не найден — кнопка «Обновить» работать не будет. Обновляйте вручную: git pull && ./install.sh"
elif [[ $(stat -c %u "$PROJECT_DIR") != 0 ]]; then
  warn "Папка $PROJECT_DIR принадлежит не root — кнопку «Обновить» не включаю (помощник работает от root)."
else
  install -d -m 755 -o root -g root "$PROJECT_DIR/update-status"
  install -d -m 755 /usr/local/libexec
  install -m 755 deploy/update_helper.py /usr/local/libexec/quickfiles-update
  sed "s#/opt/quickfiles#$PROJECT_DIR#g" deploy/quickfiles-update.service > /etc/systemd/system/quickfiles-update.service
  sed "s#/opt/quickfiles#$PROJECT_DIR#g" deploy/quickfiles-update.path > /etc/systemd/system/quickfiles-update.path
  systemctl daemon-reload
  systemctl enable --now quickfiles-update.path >/dev/null 2>&1 || warn "Не удалось включить quickfiles-update.path (см. systemctl status quickfiles-update.path)"
  python3 /usr/local/libexec/quickfiles-update "$PROJECT_DIR" status >/dev/null 2>&1 || true
  ok "Администратор может проверить и установить обновление с GitHub: меню аккаунта → Обновления"
  hint "Обновление ставится только по кнопке, само ничего не обновляется. Журнал: journalctl -u quickfiles-update"
fi

# ================================================================ запуск --
step "Запуск"
info "Собираю и запускаю контейнеры (первый раз — пара минут)…"
compose up -d --build --remove-orphans
compose ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'

if [[ -n $DOMAIN ]]; then
  info "Жду HTTPS-сертификат для $DOMAIN…"
  CERT_OK=0
  for _ in $(seq 1 40); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$DOMAIN/" || true)
    if [[ $code == 200 ]]; then CERT_OK=1; break; fi
    sleep 3
  done
  if [[ $CERT_OK -eq 1 ]]; then
    ok "HTTPS работает: $B$SITE_URL$N (сертификат Let's Encrypt будет продлеваться автоматически)"
  else
    warn "Сертификат пока не получен. Последние сообщения Caddy:"
    compose logs --tail 15 caddy 2>&1 | sed 's/^/    /'
    hint "Частые причины: A-запись ещё не обновилась, порты 80/443 закрыты файрволом хостинга,"
    hint "в Cloudflare включено оранжевое облако. После исправления: docker compose restart caddy"
  fi
else
  code=""
  for _ in $(seq 1 20); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1/" || true)
    [[ $code == 200 ]] && break
    sleep 2
  done
  [[ $code == 200 ]] && ok "Сайт работает: $B$SITE_URL$N" || warn "Сайт не ответил (код $code). Смотрите: docker compose logs vault caddy"
fi

if [[ $PROFILES == *bot* ]]; then
  info "Жду запуска бота…"
  BOT_OK=0
  for _ in $(seq 1 45); do
    if compose logs bot 2>/dev/null | grep -q "started ("; then BOT_OK=1; break; fi
    sleep 2
  done
  if [[ $BOT_OK -eq 1 ]]; then
    ok "$(compose logs bot 2>/dev/null | grep -o 'bot @.*' | tail -1)"
    # имя бота знает сам бот (он записал его в базу при запуске) — пригодится, если токен не удалось проверить
    BOT_USER=$(python3 -c 'import vaultctl; print(vaultctl.bot_username(vaultctl.open_db()) or "")')
    [[ -n $BOT_USER ]] && envset "TG_BOT_USERNAME=$BOT_USER"
    ADMIN=${ADMIN:-admin}
    ADMIN_TG=$(python3 - "$ADMIN" <<'PY'
import sys, vaultctl
u = vaultctl.get_user(vaultctl.open_db(), sys.argv[1])
print(("@" + u["tg_name"] if u["tg_name"] else "да") if u and u["tg_id"] else "")
PY
)
    LINK=""
    if [[ -n $ADMIN_TG ]]; then
      ok "Telegram администратора уже привязан: $ADMIN_TG"
    else
      LINK=$(python3 vaultctl.py tglink "$ADMIN" | grep -o 'https://t.me/[^ ]*' || true)
    fi
    if [[ -n $LINK ]]; then
      printf '\n%sПривяжите свой Telegram к администратору %s%s — откройте ссылку или наведите камеру телефона:\n  %s\n' "$B" "$ADMIN" "$N" "$LINK"
      qrencode -t ANSIUTF8 -m 2 "$LINK" 2>/dev/null || true
      hint "Ссылка одноразовая и действует 10 минут. Новую можно получить на сайте: меню профиля → Telegram bot."
    fi
  else
    warn "Бот не сообщил о запуске. Журнал:"
    compose logs --tail 20 bot tgapi 2>&1 | sed 's/^/    /'
  fi
fi

# ================================================================ итог --
printf '\n%s━━ Готово ━━%s\n' "$B$G" "$N"
cat <<EOF
  Сайт:            ${B}${SITE_URL}${N}   (вход: ${ADMIN:-admin} и ваш пароль)
  Вход по коду:    администратор входит с кодом из приложения-аутентификатора (Google Authenticator,
                   Aegis, 2FAS…). При первом входе сайт покажет QR-код — держите телефон под рукой.
$( [[ $PROFILES == *bot* ]] && printf '  Telegram-бот:    %shttps://t.me/%s%s\n' "$B" "${BOT_USER:-?}" "$N" )
  Файлы на сервере: ${PROJECT_DIR}/files
  Пользователи:    на сайте → Users   (или python3 vaultctl.py users)
  Шифрование:      файлы на диске зашифрованы. ${B}Сохраните копию ключа${N} вне сервера:
                   на сайте → меню аккаунта → Шифрование   (или python3 vaultctl.py key)

  Полезные команды (из ${PROJECT_DIR}):
    docker compose ps                 состояние
    docker compose logs -f            журнал
    git pull && ./install.sh          обновить (или на сайте: меню аккаунта → Обновления)
    python3 vaultctl.py passwd ${ADMIN:-admin}   сбросить пароль
    python3 vaultctl.py 2fa-off ${ADMIN:-admin}  сбросить вход по коду (если потерян телефон)
EOF
