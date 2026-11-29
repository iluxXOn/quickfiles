#!/usr/bin/env bash
# quickfiles — установка на сервер Debian 13: сайт + HTTPS + Telegram-бот.
#
#   git clone https://github.com/iluxXOn/quickfiles.git /opt/quickfiles
#   sudo bash /opt/quickfiles/install.sh
#
# или одной строкой (для публичного репозитория):
#   curl -fsSL https://raw.githubusercontent.com/iluxXOn/quickfiles/main/install.sh | sudo bash
#
# Шаги:
#   1. пакеты и Docker
#   2. проект в /opt/quickfiles (при повторном запуске — обновление)
#   3. домен: проверка, что A-запись указывает на этот сервер
#   4. порты 80/443 и файрвол
#   5. администратор сайта
#   6. Telegram-бот: токен от @BotFather, по желанию файлы до 2 ГБ
#   7. запуск в Docker; SSL-сертификат Let's Encrypt Caddy получает и продлевает сам
#   8. проверка HTTPS и бота, ссылка для привязки Telegram
#
# Скрипт можно запускать повторно: уже сделанное он не ломает, а предлагает изменить.
# Переменные: QUICKFILES_DIR (по умолчанию /opt/quickfiles), QUICKFILES_REPO, QUICKFILES_BRANCH.

set -Eeuo pipefail

REPO_URL="${QUICKFILES_REPO:-https://github.com/iluxXOn/quickfiles.git}"
BRANCH="${QUICKFILES_BRANCH:-main}"
DIR="${QUICKFILES_DIR:-/opt/quickfiles}"
TTY=/dev/tty

if [ -t 1 ]; then
  B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' D=$'\e[2m' N=$'\e[0m'
else
  B='' G='' Y='' R='' D='' N=''
fi
step() { printf '\n%s==> %s%s\n' "$B" "$*" "$N"; }
ok()   { printf '  %s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; }
info() { printf '  %s\n' "$*"; }
hint() { printf '  %s%s%s\n' "$D" "$*" "$N"; }
die()  { printf '\n%sОшибка:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
trap 'die "команда на строке $LINENO завершилась с ошибкой (подробности выше)"' ERR

ask() {  # ask ПЕРЕМЕННАЯ "вопрос" [ответ по умолчанию]
  local __var=$1 __q=$2 __def=${3-} __a=''
  [ -n "$__def" ] && __q="$__q [$__def]"
  read -r -p "  $__q: " __a < "$TTY" || true
  printf -v "$__var" '%s' "${__a:-$__def}"
}

yesno() {  # yesno "вопрос" y|n  -> код 0, если «да»
  local def=${2:-n} a='' h='[y/N]'
  [ "$def" = y ] && h='[Y/n]'
  read -r -p "  $1 $h " a < "$TTY" || true
  a=${a:-$def}
  case "${a,,}" in y|yes|д|да) return 0 ;; *) return 1 ;; esac
}

env_get() {  # значение ключа из .env текущего проекта
  [ -f "$DIR/.env" ] || return 0
  sed -n "s/^$1=//p" "$DIR/.env" | tail -n 1
}

env_set() {  # env_set КЛЮЧ ЗНАЧЕНИЕ (пустое значение удаляет ключ) — через vaultctl, с сохранением комментариев
  python3 - "$1" "$2" <<'PY'
import sys
sys.path.insert(0, ".")
import vaultctl
vaultctl.write_env({sys.argv[1]: sys.argv[2] or None})
PY
}

# --------------------------------------------------------------------------

main() {
  [ "$(id -u)" -eq 0 ] || die "запустите от root:  sudo bash install.sh"
  { : < "$TTY"; } 2>/dev/null || die "нужен интерактивный терминал: запустите скрипт в SSH-сессии"

  printf '%squickfiles%s — файлохранилище с Telegram-ботом. Установка займёт 3–5 минут.\n' "$B" "$N"
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    if [ "${ID:-}" != debian ]; then
      warn "скрипт рассчитан на Debian 13, а здесь ${PRETTY_NAME:-неизвестная система}. Продолжаю, но возможны сюрпризы."
    elif [ "${VERSION_ID:-}" != 13 ]; then
      warn "скрипт рассчитан на Debian 13, а здесь Debian ${VERSION_ID:-?}. Продолжаю."
    fi
  fi

  install_packages
  get_project
  cd "$DIR"
  choose_domain
  check_ports
  setup_admin
  setup_bot
  start_services
  verify
  summary
}

# ------------------------------------------------------------ 1. пакеты --

install_packages() {
  step "1/8 Пакеты и Docker"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq ca-certificates curl git python3 iproute2 openssl >/dev/null
  ok "git, curl, python3"
  if ! command -v docker >/dev/null 2>&1; then
    info "Ставлю Docker с get.docker.com (1–2 минуты)…"
    curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
    sh /tmp/get-docker.sh >/var/log/quickfiles-docker-install.log 2>&1 \
      || die "Docker не установился, журнал: /var/log/quickfiles-docker-install.log"
    rm -f /tmp/get-docker.sh
  fi
  systemctl enable --now docker >/dev/null 2>&1 || true
  docker compose version >/dev/null 2>&1 || die "нет docker compose: apt-get install docker-compose-plugin"
  ok "$(docker --version | cut -d, -f1), $(docker compose version --short 2>/dev/null | sed 's/^/compose /')"
}

# ------------------------------------------------------------ 2. проект --

get_project() {
  step "2/8 Проект"
  local self=''
  self=$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || true)
  if [ -n "$self" ] && [ -f "$self/vaultctl.py" ] && [ -f "$self/docker-compose.yml" ]; then
    DIR=$self
  fi
  if [ -f "$DIR/vaultctl.py" ]; then
    ok "папка проекта: $DIR"
    if [ -d "$DIR/.git" ] && [ -f "$DIR/.env" ] && yesno "Обновить проект до последней версии (git pull)?" y; then
      git -C "$DIR" pull --ff-only || warn "git pull не удался — продолжаю с текущей версией"
    fi
  else
    info "Скачиваю $REPO_URL в $DIR…"
    git clone --branch "$BRANCH" "$REPO_URL" "$DIR" \
      || die "не удалось скачать проект. Для приватного репозитория нужен deploy key — см. README"
    ok "скачано в $DIR"
  fi
}

# ------------------------------------------------------------- 3. домен --

DOMAIN=''
PUBLIC_IP=''

dns_matches() {  # 0 — домен указывает на этот сервер
  local d=$1 a4 a6
  a4=$(getent ahostsv4 "$d" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' || true)
  a6=$(getent ahostsv6 "$d" 2>/dev/null | awk '{print $1}' | grep -v '^::ffff:' | sort -u | tr '\n' ' ' || true)
  if [ -z "${a4// /}" ]; then
    warn "$d пока не находится в DNS (нет A-записи)"
    return 1
  fi
  if [ -n "$PUBLIC_IP" ] && [[ " $a4" != *" $PUBLIC_IP "* ]]; then
    warn "$d указывает на ${a4% }, а IP этого сервера — $PUBLIC_IP"
    return 1
  fi
  if [ -n "${a6// /}" ]; then
    local my6=''
    my6=$(ip -6 addr show scope global 2>/dev/null | awk '/inet6/{sub("/.*","",$2); print $2}' | tr '\n' ' ' || true)
    local x
    for x in $a6; do
      if [[ " $my6 " != *" $x "* ]]; then
        warn "у $d есть AAAA-запись (IPv6) $x, которой нет на этом сервере."
        hint "Let's Encrypt может проверять домен через IPv6 и не выдать сертификат. Удалите AAAA-запись"
        hint "или укажите в ней IPv6 этого сервера."
        return 1
      fi
    done
  fi
  if [ -n "$PUBLIC_IP" ]; then ok "$d → $PUBLIC_IP"; else ok "$d → ${a4% } (IP сервера определить не удалось)"; fi
  return 0
}

dns_help() {
  info ""
  info "Как настроить: в панели, где куплен домен (или в DNS-сервисе, например Cloudflare), добавьте запись"
  info "  ${B}Тип: A   Имя: files${N} (поддомен, или @ для самого домена)   ${B}Значение: ${PUBLIC_IP:-IP_СЕРВЕРА}${N}   TTL: авто"
  hint "В Cloudflare выключите оранжевое облако (Proxy) — режим «DNS only»."
  hint "Изменения DNS обычно расходятся за 5–30 минут."
  hint "Нет домена? Бесплатный поддомен: https://www.duckdns.org (вход через GitHub/Google, впишите IP сервера)."
}

choose_domain() {
  step "3/8 Домен и SSL"
  PUBLIC_IP=$(curl -4 -fsS --max-time 6 https://api.ipify.org 2>/dev/null \
    || curl -4 -fsS --max-time 6 https://ifconfig.me 2>/dev/null || true)
  [[ "$PUBLIC_IP" =~ ^[0-9]+(\.[0-9]+){3}$ ]] || PUBLIC_IP=''
  info "IP этого сервера: ${B}${PUBLIC_IP:-не удалось определить}${N}"
  info "Для HTTPS нужен домен, A-запись которого указывает на этот IP, например files.example.com."
  info "Сертификат Let's Encrypt получит и будет продлевать Caddy — ничего настраивать не нужно."
  local cur
  cur=$(env_get DOMAIN)
  [ "$cur" = ":80" ] && cur=''
  while true; do
    ask DOMAIN "Домен (пусто — без домена, только HTTP)" "$cur"
    DOMAIN=${DOMAIN,,}
    DOMAIN=${DOMAIN#http://}
    DOMAIN=${DOMAIN#https://}
    DOMAIN=${DOMAIN%%/*}
    if [ -z "$DOMAIN" ]; then
      warn "Без домена сайт работает по HTTP: пароли и файлы идут по сети без шифрования."
      if yesno "Продолжить без домена?" n; then return; fi
      continue
    fi
    if ! [[ "$DOMAIN" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]]; then
      warn "«$DOMAIN» не похож на домен. Пример: files.example.com"
      continue
    fi
    if dns_matches "$DOMAIN"; then return; fi
    dns_help
    while true; do
      info ""
      info "1) проверить ещё раз   2) ввести другой домен   3) продолжить всё равно   4) без домена (HTTP)"
      local c=''
      ask c "Выбор" "1"
      case "$c" in
        1) if dns_matches "$DOMAIN"; then return; fi ;;
        2) cur=''; continue 2 ;;
        3) warn "продолжаю: сертификат появится, когда DNS заработает (Caddy будет пробовать сам)"; return ;;
        4) DOMAIN=''; return ;;
      esac
    done
  done
}

# -------------------------------------------------------------- 4. порты --

check_ports() {
  step "4/8 Порты 80 и 443"
  local busy
  busy=$(ss -Hltnp '( sport = :80 or sport = :443 )' 2>/dev/null | grep -v 'docker-proxy' || true)
  if [ -n "$busy" ]; then
    warn "порты 80/443 заняты другой программой — Caddy не сможет на них работать:"
    printf '%s\n' "$busy" | awk '{print "      " $4 "  " $6}'
    hint "Обычно это nginx или apache. Остановите: systemctl disable --now nginx apache2"
    yesno "Продолжить всё равно?" n || die "освободите порты 80 и 443 и запустите скрипт снова"
  else
    ok "свободны"
  fi
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null && ufw allow 443/udp >/dev/null
    ok "ufw: открыты 80/tcp, 443/tcp, 443/udp"
  fi
  if systemctl is-active -q firewalld 2>/dev/null; then
    firewall-cmd -q --permanent --add-service=http --add-service=https && firewall-cmd -q --reload
    ok "firewalld: открыты http и https"
  fi
  hint "Если у хостинга есть свой файрвол в панели (Security groups и т. п.) — откройте там TCP 80 и 443."
}

# ------------------------------------------------------- 5. администратор --

setup_admin() {
  step "5/8 Администратор сайта"
  if [ -n "$(env_get VAULT_SECRET_KEY)" ] && [ -f data/vault.db ]; then
    python3 vaultctl.py domain "$DOMAIN" >/dev/null
    ok "сайт уже настроен, домен: ${DOMAIN:-без домена (HTTP)}"
    if yesno "Сбросить пароль администратора?" n; then
      local name=''
      ask name "Имя пользователя" "admin"
      python3 vaultctl.py passwd "$name" < "$TTY" || warn "пароль не изменён"
    fi
  else
    info "Придумайте имя и пароль — с ними вы будете входить на сайт."
    python3 vaultctl.py init --domain "$DOMAIN" < "$TTY"
  fi
  if [ -z "$DOMAIN" ] && [ -n "$PUBLIC_IP" ]; then
    env_set VAULT_PUBLIC_URL "http://$PUBLIC_IP"   # адрес для ссылок, которые выдаёт бот
  else
    env_set VAULT_PUBLIC_URL ""
  fi
}

# ------------------------------------------------------------ 6. бот --

setup_bot() {
  step "6/8 Telegram-бот"
  info "Бот принимает файлы прямо из Telegram и сохраняет их на сайт, а также отдаёт файлы обратно."
  info "Пользоваться им могут только пользователи сайта, каждый — со своими правами и папкой."
  if [ -n "$(env_get TG_BOT_TOKEN)" ]; then
    ok "бот уже подключён: @$(env_get TG_BOT_USERNAME)"
    if ! yesno "Перенастроить бота (другой токен, большие файлы)?" n; then return; fi
  elif ! yesno "Подключить Telegram-бота?" y; then
    hint "Подключить позже: cd $DIR && python3 vaultctl.py telegram && docker compose up -d --build"
    return
  fi
  python3 vaultctl.py telegram < "$TTY" || warn "бот не настроен. Повторить: python3 vaultctl.py telegram"
}

# ----------------------------------------------------------- 7. запуск --

has_profile() { [[ ",$(env_get COMPOSE_PROFILES)," == *",$1,"* ]]; }

start_services() {
  step "7/8 Запуск"
  # бот или сервер Bot API выключены в настройках — убираем их контейнеры, если остались
  has_profile bot || docker compose --profile bot rm -sf bot >/dev/null 2>&1 || true
  has_profile bigfiles || docker compose --profile bigfiles rm -sf tgapi >/dev/null 2>&1 || true
  info "Собираю и запускаю контейнеры (первый раз — пара минут)…"
  docker compose up -d --build
  ok "контейнеры запущены: $(docker compose ps --services --status running | tr '\n' ' ')"
}

# --------------------------------------------------------- 8. проверка --

SITE_URL=''

verify() {
  step "8/8 Проверка"
  local code='' _
  if [ -n "$DOMAIN" ]; then
    SITE_URL="https://$DOMAIN"
    info "Жду SSL-сертификат от Let's Encrypt (обычно до минуты)…"
    for _ in $(seq 1 30); do
      code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$SITE_URL/" 2>/dev/null || true)
      [ "$code" = 200 ] && break
      sleep 4
    done
    if [ "$code" = 200 ]; then
      local cert
      cert=$(echo | openssl s_client -connect "$DOMAIN:443" -servername "$DOMAIN" 2>/dev/null \
        | openssl x509 -noout -issuer -enddate 2>/dev/null | sed -e 's/^issuer=.*O *= *\([^,]*\).*/выдан: \1/' \
        -e 's/^notAfter=/действует до: /' | tr '\n' ' ' || true)
      ok "$SITE_URL работает. Сертификат ${cert:-получен}"
    else
      warn "HTTPS пока не отвечает. Последние строки журнала Caddy:"
      docker compose logs --tail 15 caddy 2>/dev/null | sed 's/^/      /' || true
      hint "Частые причины: A-запись ещё не обновилась, порты 80/443 закрыты файрволом хостинга,"
      hint "у домена есть AAAA-запись на другой сервер. Caddy пробует снова сам — проверьте через пару минут:"
      hint "  curl -I $SITE_URL     docker compose logs -f caddy"
    fi
  else
    SITE_URL="http://${PUBLIC_IP:-IP_СЕРВЕРА}"
    for _ in $(seq 1 15); do
      code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1/ 2>/dev/null || true)
      [ "$code" = 200 ] && break
      sleep 2
    done
    if [ "$code" = 200 ]; then ok "сайт отвечает: $SITE_URL"; else warn "сайт не отвечает, журнал: docker compose logs vault caddy"; fi
  fi

  if has_profile bot; then
    local started=''
    for _ in $(seq 1 20); do
      started=$(docker compose logs bot 2>/dev/null | grep -o 'bot started: @[A-Za-z0-9_]*' | tail -n 1 || true)
      [ -n "$started" ] && break
      sleep 3
    done
    if [ -n "$started" ]; then
      ok "бот работает: ${started#bot started: }"
      info ""
      python3 vaultctl.py tglink --ttl 30 | sed 's/^/  /'
      hint "Другие пользователи привязывают себя сами: на сайте меню профиля → «Telegram bot…»."
    else
      warn "бот не запустился. Журнал:"
      docker compose logs --tail 15 bot 2>/dev/null | sed 's/^/      /' || true
    fi
  fi
}

summary() {
  printf '\n%sГотово!%s\n' "$G$B" "$N"
  info "Сайт:      $SITE_URL"
  has_profile bot && info "Бот:       https://t.me/$(env_get TG_BOT_USERNAME)"
  info "Папка:     $DIR   (files/ — файлы, data/ — пользователи, .env — настройки)"
  info ""
  info "Полезное:"
  info "  cd $DIR"
  info "  git pull && docker compose up -d --build     обновить"
  info "  docker compose logs -f vault bot              журнал"
  info "  python3 vaultctl.py useradd -p rws bob        новый пользователь (или раздел Users на сайте)"
  info "  python3 vaultctl.py telegram                  сменить токен бота / включить файлы до 2 ГБ"
  info "  sudo bash install.sh                          пройти настройку заново"
}

main "$@"
