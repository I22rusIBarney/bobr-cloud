#!/usr/bin/env bash
# Установщик Bobr Cloud. Запуск на чистом VPS (Ubuntu/Debian) от root: sudo ./install.sh
# После установки доступна короткая команда bcloud (bcloud help — список команд).
set -euo pipefail
CALLER_PWD="${BCLOUD_CWD:-$PWD}"  # откуда запустили — для относительных путей (bcloud restore файл)
cd "$(dirname "$(readlink -f "$0")")"

C_B=$'\e[1m'; C_G=$'\e[32m'; C_Y=$'\e[33m'; C_R=$'\e[31m'; C_0=$'\e[0m'
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s✔%s %s\n' "$C_G" "$C_0" "$*"; }
warn() { printf '%s!%s %s\n' "$C_Y" "$C_0" "$*"; }
die()  { printf '%s✖ %s%s\n' "$C_R" "$*" "$C_0" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Запустите от root: sudo ./install.sh"

compose() { docker compose "$@"; }

# Команда bcloud в /usr/local/bin: работает из любой папки и сама поднимает права через sudo
install_cli() {
  local dir; dir="$(pwd)"
  cat > /usr/local/bin/bcloud <<EOF
#!/usr/bin/env bash
# Bobr Cloud — управление ботом. Создано установщиком из ${dir}
if [[ \$EUID -ne 0 ]]; then exec sudo "\$0" "\$@"; fi
export BCLOUD_CWD="\$PWD"
cd "${dir}" || { echo "Папка бота ${dir} не найдена — запустите install.sh из новой папки"; exit 1; }
exec ./install.sh "\${@:-help}"
EOF
  chmod 755 /usr/local/bin/bcloud
  install_autoupdate
}

# Автообновление: таймер раз в час (bcloud _auto решает, пора ли) и «Обновить сейчас» из админки (файл data/update-now)
install_autoupdate() {
  command -v systemctl >/dev/null || return 0
  local dir; dir="$(pwd)"
  cat > /etc/systemd/system/bcloud-auto.service <<'EOF2'
[Unit]
Description=Bobr Cloud: автообновление
After=docker.service
[Service]
Type=oneshot
ExecStart=/usr/local/bin/bcloud _auto
EOF2
  cat > /etc/systemd/system/bcloud-auto.timer <<'EOF2'
[Unit]
Description=Bobr Cloud: проверка обновлений раз в час
[Timer]
OnCalendar=*-*-* *:17:00
RandomizedDelaySec=120
[Install]
WantedBy=timers.target
EOF2
  cat > /etc/systemd/system/bcloud-update-now.path <<EOF2
[Unit]
Description=Bobr Cloud: обновление по кнопке из админки
[Path]
PathExists=${dir}/data/update-now
Unit=bcloud-auto.service
[Install]
WantedBy=multi-user.target
EOF2
  # Доступ по SSH из админки: бот пишет data/ssh-mode, а bcloud _ssh открывает или закрывает порт в ufw —
  # сразу по изменению файла и раз в минуту (закрыть по истечении времени, аварийно открыть, если бот лежит)
  cat > /etc/systemd/system/bcloud-ssh.service <<'EOF2'
[Unit]
Description=Bobr Cloud: доступ по SSH из админки
[Service]
Type=oneshot
ExecStart=/usr/local/bin/bcloud _ssh
EOF2
  cat > /etc/systemd/system/bcloud-ssh.timer <<'EOF2'
[Unit]
Description=Bobr Cloud: проверка доступа по SSH раз в минуту
[Timer]
OnBootSec=30
OnUnitActiveSec=60
AccuracySec=5
[Install]
WantedBy=timers.target
EOF2
  cat > /etc/systemd/system/bcloud-ssh.path <<EOF2
[Unit]
Description=Bobr Cloud: переключение SSH из админки
[Path]
PathModified=${dir}/data/ssh-mode
Unit=bcloud-ssh.service
[Install]
WantedBy=multi-user.target
EOF2
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl enable --now bcloud-auto.timer bcloud-update-now.path bcloud-ssh.timer bcloud-ssh.path >/dev/null 2>&1 || true
}

# версия для админки: коммит, дата, заголовок; откуда обновляться
write_version() {
  [[ -d .git ]] || return 0
  mkdir -p data
  git log -1 --format='%H%x09%cd%x09%s' --date=format:'%d.%m.%Y %H:%M' > data/version.txt 2>/dev/null || true
  git config --get remote.origin.url > data/origin.txt 2>/dev/null || true
}

# ───────── Готовый образ из GitHub ─────────
# Образ собирается в GitHub Actions после прохождения тестов (ghcr.io/<владелец>/<репозиторий>:sha-<коммит>).
# Сервер только скачивает изменившиеся слои — без сборки и pip на VPS. Нет образа — собираем на месте.
gh_repo() { git config --get remote.origin.url 2>/dev/null | sed -E 's#(\.git)?/*$##; s#^.*github\.com[:/]##'; }
pull_image() {  # $1 — полный sha коммита. 0 — образ скачан, 1 — собрать на сервере, 2 — тесты не прошли
  local sha="$1" repo img st waited=0
  [[ "${BCLOUD_BUILD:-}" == 1 ]] && return 1          # BCLOUD_BUILD=1 bcloud update — всегда собирать на месте
  repo="$(gh_repo)"; [[ -n "$repo" ]] || return 1
  img="ghcr.io/${repo,,}:sha-$sha"
  while :; do
    if docker pull -q "$img" >/dev/null 2>&1; then
      env_set BOBR_IMAGE "$img"
      # старые версии образа больше не нужны
      docker images "ghcr.io/${repo,,}" --format '{{.Repository}}:{{.Tag}}' | grep -vx "$img" | xargs -r docker rmi >/dev/null 2>&1 || true
      return 0
    fi
    st="$(curl -fsS -m 10 "https://api.github.com/repos/$repo/actions/runs?head_sha=$sha&per_page=5" 2>/dev/null | tr -d ' \n' || true)"
    if [[ "$st" != *'"head_sha"'* ]]; then
      # GitHub не ответил (лимит запросов без входа, сеть): не собираем сразу, а ждём готовый образ — обычно он будет через 2–3 минуты
      (( waited == 0 )) && say "Не удалось узнать у GitHub, как идёт сборка, — жду готовый образ до 5 минут…"
      (( waited >= 300 )) && { warn "Готовый образ так и не появился — собираю на сервере"; return 1; }
      sleep 20; waited=$((waited + 20)); continue
    fi
    [[ "$st" == *'"conclusion":"failure"'* ]] && return 2
    if [[ "$st" != *'"status":"queued"'* && "$st" != *'"status":"in_progress"'* && "$st" != *'"status":"waiting"'* ]]; then
      warn "Готового образа для этого сервера нет — собираю на месте"; return 1
    fi
    (( waited >= 600 )) && { warn "GitHub собирает дольше 10 минут — собираю на сервере"; return 1; }
    (( waited == 0 )) && say "Новая версия ещё проходит тесты и собирается на GitHub (обычно 2–3 минуты), жду…"
    sleep 20; waited=$((waited + 20))
  done
}
# бот в контейнере работает от пользователя 10001 (см. Dockerfile): ему нужна запись в data/
BOT_UID=10001
fix_perms() { mkdir -p data && chown -R "$BOT_UID:$BOT_UID" data 2>/dev/null || true; }
# запуск: готовый образ из GitHub или сборка на месте. $1 — к какой версии откатиться, если тесты не прошли
deploy() {
  local sha rc=1
  write_version
  fix_perms
  sha="$(git rev-parse HEAD 2>/dev/null || true)"
  if [[ -n "$sha" ]]; then pull_image "$sha" && rc=0 || rc=$?; fi
  if [[ $rc == 2 ]]; then
    if [[ -n "${1:-}" ]] && git reset -q --keep "$1"; then
      die "Тесты этой версии на GitHub не прошли — обновление отменено, бот продолжает работать на версии $1"
    fi
    die "Тесты этой версии на GitHub не прошли — обновление не применено (бот работает на прежней версии)"
  fi
  if [[ $rc == 0 ]]; then
    ok "Готовый образ с GitHub скачан"
    compose up -d
  else
    env_set BOBR_IMAGE "bobr-cloud-bot:local"
    compose up -d --build
  fi
}

# ───────── Caddy: основной домен и (по желанию) свой домен консоли VNC ─────────
env_get() { [[ -f .env ]] && sed -n "s/^$1='\{0,1\}\([^']*\)'\{0,1\}$/\1/p" .env | tail -1; }
env_set() {
  if grep -q "^$1=" .env 2>/dev/null; then sed -i "s|^$1=.*|$1='$2'|" .env; else printf "%s='%s'\n" "$1" "$2" >> .env; fi
}
write_caddyfile() {  # $1 — домен бота, $2 — домен консоли (может быть пустым)
  printf '%s {\n\treverse_proxy bot:8080\n}\n' "$1" > Caddyfile
  if [[ -n "${2:-}" ]]; then
    cat >> Caddyfile <<CADDY

# консоль VNC под своим доменом: прозрачный прокси на Astra (страница и WebSocket)
$2 {
	# без журнала запросов: путь /<токен> — это пропуск в консоль сервера
	# страница консоли — через бота: в ней адрес подключения Astra заменяется на наш домен
	@page path_regexp ^/[A-Za-z0-9_-]{16,128}$
	handle @page {
		rewrite * /_vnc{path}
		reverse_proxy bot:8080
	}
	# файлы консоли и поток /vnc-ws/ — напрямую на Astra
	handle {
		reverse_proxy https://vnc.astravps.co {
			header_up Host vnc.astravps.co
			header_up Origin https://vnc.astravps.co
			header_up Referer https://vnc.astravps.co/
			header_up -X-Forwarded-For
			header_up -X-Forwarded-Host
			header_up -X-Forwarded-Proto
			# cookie и редиректы Astra — на наш домен, иначе браузер их отбросит
			header_down Set-Cookie "(?i)domain=\.?vnc\.astravps\.co" "Domain=$2"
			header_down Set-Cookie "(?i)domain=\.?astravps\.co" "Domain=$2"
			header_down Location "https://vnc\.astravps\.co" "https://$2"
			header_down -Content-Security-Policy
			transport http {
				tls_server_name vnc.astravps.co
			}
		}
	}
}
CADDY
  fi
  # дополнительные сайты других программ на этом сервере (bcloud site add): sites/*.caddy
  local f
  for f in sites/*.caddy; do
    [[ -f "$f" ]] || continue
    printf '\n# %s\n' "$f" >> Caddyfile
    cat "$f" >> Caddyfile
  done
}

main_domain() { local m; m="$(env_get PUBLIC_URL)"; m="${m#https://}"; printf '%s' "${m%%/*}"; }
reload_caddy() {
  write_caddyfile "$(main_domain)" "$(env_get VNC_DOMAIN)"
  compose up -d --force-recreate caddy >/dev/null 2>&1 || compose restart caddy
}

# Сайт другой программы за Caddy bcloud (общие порты 80/443): bcloud site add ИМЯ ДОМЕН АДРЕС
site_cmd() {
  [[ -f .env ]] || die "Сначала установите бота: sudo ./install.sh"
  local act="${1:-}" name="${2:-}" dom="${3:-}" up="${4:-}"
  case "$act" in
    add)
      [[ "$name" =~ ^[a-z0-9-]{2,32}$ ]] || die "Имя: латиница, цифры и дефис"
      dom="${dom#https://}"; dom="${dom%%/*}"; dom="${dom,,}"
      [[ "$dom" =~ ^[a-z0-9.-]+\.[a-z]{2,}$ ]] || die "Неверный домен: $dom"
      [[ "$up" =~ ^[A-Za-z0-9_.-]+:[0-9]{2,5}$ ]] || die "Адрес вида имя-контейнера:порт, например nodes:8080"
      [[ "$dom" != "$(main_domain)" && "$dom" != "$(env_get VNC_DOMAIN)" ]] || die "Домен $dom уже занят bcloud"
      mkdir -p sites
      printf '%s {\n\treverse_proxy %s\n}\n' "$dom" "$up" > "sites/$name.caddy"
      reload_caddy; ok "Сайт $name: https://$dom → $up" ;;
    rm)
      [[ -f "sites/$name.caddy" ]] || die "Сайта $name нет"
      rm -f "sites/$name.caddy"; reload_caddy; ok "Сайт $name убран" ;;
    ""|list)
      local f any=""
      for f in sites/*.caddy; do [[ -f "$f" ]] || continue; any=1; say "$(basename "$f" .caddy): $(head -1 "$f" | sed 's/ {$//')"; done
      [[ -n "$any" ]] || say "Дополнительных сайтов нет" ;;
    network)  # имя docker-сети bcloud — к ней подключаются программы, чьи сайты обслуживает Caddy bcloud
      docker inspect "$(compose ps -q caddy)" -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' | head -1 ;;
    *) die "bcloud site [list|add ИМЯ ДОМЕН АДРЕС|rm ИМЯ|network]" ;;
  esac
}

vnc_domain_cmd() {
  [[ -f .env ]] || die "Сначала установите бота: sudo ./install.sh"
  local d="${1:-}" main cur ip res a
  main="$(env_get PUBLIC_URL)"; main="${main#https://}"; main="${main%%/*}"
  cur="$(env_get VNC_DOMAIN)"
  if [[ -z "$d" ]]; then
    say "Консоль VNC сейчас: ${cur:-адрес Astra (свой домен не настроен)}"
    say "Включить:  bcloud vnc vnc.${main#*.}   (A-запись поддомена — на IP этого сервера)"
    say "Выключить: bcloud vnc off"
    return 0
  fi
  if [[ "$d" == off ]]; then
    d=""
  else
    d="${d#https://}"; d="${d%%/*}"; d="${d,,}"
    [[ "$d" =~ ^[a-z0-9.-]+\.[a-z]{2,}$ ]] || die "Неверный домен: $d"
    [[ "$d" != "$main" ]] || die "Нужен отдельный поддомен, не $main — например vnc.${main#*.}"
    ip=$(curl -fsS -4 -m 5 https://api.ipify.org 2>/dev/null || true)
    res=$(getent ahostsv4 "$d" 2>/dev/null | awk '{print $1; exit}' || true)
    if [[ -n "$ip" && "$res" != "$ip" ]]; then
      warn "$d сейчас указывает на «${res:-ничего}», а не на этот сервер ($ip)."
      warn "Добавьте A-запись $d → $ip, иначе сертификат не выпустится."
      read -r -p "Продолжить всё равно? [y/N] " a; [[ "$a" =~ ^[yYдД] ]] || { say "Отменено"; return 0; }
    fi
  fi
  env_set VNC_DOMAIN "$d"
  write_caddyfile "$main" "$d"
  compose up -d --force-recreate caddy >/dev/null 2>&1 || compose restart caddy
  compose up -d --force-recreate bot >/dev/null 2>&1 || compose restart bot
  if [[ -n "$d" ]]; then
    ok "Консоль VNC теперь открывается по адресу https://$d/…"
    say "Сертификат выпустится за минуту. Проверьте: откройте консоль в кабинете."
  else
    ok "Свой домен консоли выключен — ссылки снова ведут на Astra"
  fi
}

# ───────── защита сервера ─────────
api_token_cmd() {
  [[ -f .env ]] || die "Сначала установите бота: sudo ./install.sh"
  local t; t="$(env_get SERVICE_TOKEN)"
  case "${1:-}" in
    off) env_set SERVICE_TOKEN ""; compose up -d --force-recreate bot >/dev/null 2>&1 || compose restart bot
         ok "Служебный API выключен"; return 0 ;;
    new) t="" ;;
    "") ;;
    *) die "bcloud api-token [new|off]" ;;
  esac
  if [[ -z "$t" ]]; then
    t="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-40)"
    env_set SERVICE_TOKEN "$t"
    compose up -d --force-recreate bot >/dev/null 2>&1 || compose restart bot
    ok "Выпущен новый токен (старый больше не действует)"
  fi
  local m; m="$(env_get PUBLIC_URL)"
  say "Адрес API: ${m%/}/api/svc"
  say "Токен:     $t"
  say "Токен даёт доступ к балансам всех клиентов (покупки от их имени) — храните как пароль."
}

# sshd -T падает без /run/sshd (Ubuntu 24.04: SSH запускается по сокету, папка появляется при первом входе),
# а под set -euo pipefail это молча обрывало bcloud harden
sshd_conf() { mkdir -p /run/sshd 2>/dev/null || true; sshd -T 2>/dev/null || true; }
ssh_port() { sshd_conf | awk '/^port /{print $2; exit}'; }

harden() {
  command -v apt-get >/dev/null || die "Поддерживаются Ubuntu и Debian"
  local port dir keys pw_off="no"
  port="$(ssh_port)"; port="${port:-22}"
  dir="$(pwd)"
  keys=0; [[ -s /root/.ssh/authorized_keys ]] && keys=$(grep -cE '^(ssh-|ecdsa-|sk-)' /root/.ssh/authorized_keys || true)
  cat <<EOF
${C_B}Защита сервера${C_0}
  • Файрвол UFW: входящие закрыты, кроме SSH (порт ${port}), 80 и 443
  • fail2ban: блокировка IP после 5 неудачных входов по SSH (на час, повторно — дольше)
  • SSH: не больше 3 попыток за подключение, без пустых паролей и X11
  • Автоматические обновления безопасности Ubuntu
  • Защита сетевого стека (sysctl) и уведомления о входах по SSH в бота
Текущую SSH-сессию не закрывайте, пока не проверите вход в новом окне.
EOF
  read -r -p "Продолжить? [y/N] " a; [[ "$a" =~ ^[yYдД] ]] || { say "Отменено"; return; }
  if (( keys > 0 )); then
    say; say "Найдено SSH-ключей у root: ${keys}. Можно запретить вход по паролю — это главная защита от взлома."
    say "Перед этим убедитесь, что входите именно по ключу, иначе потеряете доступ."
    read -r -p "Запретить вход по паролю? [y/N] " a; [[ "$a" =~ ^[yYдД] ]] && pw_off="yes"
  else
    warn "SSH-ключей у root нет — вход по паролю оставляю. Настройте ключ и запустите bcloud harden ещё раз."
  fi

  say "Устанавливаю пакеты…"
  apt-get update -qq >/dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ufw fail2ban unattended-upgrades >/dev/null || die "Не удалось установить пакеты"

  # 1. файрвол: существующие правила не сбрасываем, только добавляем нужные
  ufw default deny incoming >/dev/null
  ufw default allow outgoing >/dev/null
  ufw allow "${port}/tcp" comment 'SSH' >/dev/null
  # страховка: открываем все порты, на которых реально слушает sshd, чтобы не потерять доступ
  local ports="$port"
  for p in $(ss -tlnpH 2>/dev/null | awk '/sshd/{n=split($4,a,":"); print a[n]}' | sort -u); do
    if [[ "$p" =~ ^[0-9]+$ && "$p" != "$port" ]]; then ufw allow "${p}/tcp" comment 'SSH' >/dev/null; ports="${ports},${p}"; fi
  done
  ufw allow 80/tcp comment 'HTTP (Caddy)' >/dev/null
  ufw allow 443/tcp comment 'HTTPS (Caddy)' >/dev/null
  ufw --force enable >/dev/null
  ok "Файрвол включён: открыты ${ports} (SSH), 80, 443"

  # 2. хук событий: входы по SSH и блокировки → data/host-events.jsonl → бот
  cat > /usr/local/sbin/bcloud-event <<EOF
#!/bin/sh
# Bobr Cloud: события сервера для бота (создано bcloud harden)
F="${dir}/data/host-events.jsonl"
clean() { printf '%s' "\$1" | tr -cd 'A-Za-z0-9._:@-' | cut -c1-64; }
case "\$1" in
  login) [ "\$PAM_TYPE" = "open_session" ] || exit 0
         printf '{"type":"login","user":"%s","ip":"%s","ts":%s}\n' "\$(clean "\$PAM_USER")" "\$(clean "\$PAM_RHOST")" "\$(date +%s)" >> "\$F" ;;
  ban)   printf '{"type":"ban","ip":"%s","jail":"%s","ts":%s}\n' "\$(clean "\$2")" "\$(clean "\$3")" "\$(date +%s)" >> "\$F" ;;
esac
chmod 644 "\$F" 2>/dev/null  # бот работает не от root — файл должен читаться всеми
exit 0
EOF
  chmod 755 /usr/local/sbin/bcloud-event
  grep -qs bcloud-event /etc/pam.d/sshd || echo "session optional pam_exec.so quiet /usr/local/sbin/bcloud-event login" >> /etc/pam.d/sshd

  # 3. fail2ban
  mkdir -p /etc/fail2ban/action.d /etc/fail2ban/jail.d
  cat > /etc/fail2ban/action.d/bcloud-notify.conf <<'EOF'
[Definition]
actionban = /usr/local/sbin/bcloud-event ban <ip> <name>
actionunban =
EOF
  cat > /etc/fail2ban/jail.d/bcloud.conf <<EOF
# Bobr Cloud (bcloud harden)
[DEFAULT]
bantime = 1h
bantime.increment = true
bantime.maxtime = 1w
findtime = 10m
maxretry = 5
ignoreip = 127.0.0.1/8 ::1

[sshd]
enabled = true
port = ${ports}
backend = systemd
action = %(action_)s
         bcloud-notify
EOF
  systemctl enable fail2ban >/dev/null 2>&1 || true
  systemctl restart fail2ban || die "fail2ban не запустился: journalctl -u fail2ban"
  ok "fail2ban следит за SSH"

  # 4. SSH: отдельный файл, первые значения в sshd_config.d имеют приоритет
  mkdir -p /etc/ssh/sshd_config.d
  {
    echo "# Bobr Cloud (bcloud harden). Удалите файл, чтобы вернуть прежние настройки."
    echo "MaxAuthTries 3"
    echo "LoginGraceTime 30"
    echo "PermitEmptyPasswords no"
    echo "X11Forwarding no"
    echo "ClientAliveInterval 300"
    echo "ClientAliveCountMax 2"
    if [[ "$pw_off" == "yes" ]]; then
      echo "PasswordAuthentication no"
      echo "KbdInteractiveAuthentication no"
      echo "PermitRootLogin prohibit-password"
    fi
  } > /etc/ssh/sshd_config.d/00-bcloud.conf
  mkdir -p /run/sshd 2>/dev/null || true
  if sshd -t 2>/dev/null; then
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    ok "SSH усилен" ; [[ "$pw_off" == "yes" ]] && ok "Вход по паролю отключён — только по ключу"
  else
    rm -f /etc/ssh/sshd_config.d/00-bcloud.conf
    warn "Проверка конфигурации SSH не прошла — SSH оставлен как был"
  fi

  # 5. автообновления безопасности и сетевой стек
  printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades
  cat > /etc/sysctl.d/90-bcloud.conf <<'EOF'
# Bobr Cloud (bcloud harden)
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.icmp_echo_ignore_broadcasts = 1
EOF
  sysctl --system >/dev/null 2>&1 || true
  ok "Автообновления безопасности включены"

  mkdir -p data
  printf '{"ts":%s,"ssh_port":%s,"password_login":%s}\n' "$(date +%s)" "$port" "$([[ "$pw_off" == yes ]] && echo false || echo true)" > data/.hardened
  say
  ok "Готово. О входах по SSH и атаках бот сообщит в событие «Безопасность»."
  warn "Не закрывайте эту сессию: откройте новое окно и проверьте, что входите на сервер."
}

# ───────── доступ по SSH (переключатель в админке) ─────────
SSH_DOWN_LIMIT=900   # бот не работает 15 минут, а SSH закрыт — открываем, чтобы не остаться без доступа

ssh_ports() {  # порт из настроек sshd и все, на которых он реально слушает
  local p; p="$(ssh_port)"
  { echo "${p:-22}"; ss -tlnpH 2>/dev/null | awk '/sshd/{n=split($4,a,":"); print a[n]}'; } | grep -E '^[0-9]+$' | sort -un
}
ssh_is_open() {  # есть ли разрешающее правило ufw хотя бы для одного порта SSH
  local st p; st="$(ufw status 2>/dev/null || true)"
  for p in "$@"; do
    printf '%s\n' "$st" | grep -qE "^(${p}(/tcp)?|OpenSSH)( \(v6\))? +ALLOW" && return 0
  done
  return 1
}
ssh_want_write() {  # $1 — режим, $2 — причина: файл пишет root, но читать и подменять его должен бот
  printf '{"mode":"%s","ts":%s,"by":"%s"}\n' "$1" "$(date +%s)" "$2" > data/ssh-mode.tmp
  chown --reference=data data/ssh-mode.tmp 2>/dev/null || true; chmod 644 data/ssh-mode.tmp
  mv -f data/ssh-mode.tmp data/ssh-mode
}
ssh_state_write() {  # $1 supported(true/false) $2 open(true/false) $3 порты $4 причина
  printf '{"ts":%s,"supported":%s,"open":%s,"ports":"%s","reason":"%s"}\n' "$(date +%s)" "$1" "$2" "$3" "$4" > data/ssh-state.tmp
  chown --reference=data data/ssh-state.tmp 2>/dev/null || true; chmod 644 data/ssh-state.tmp
  mv -f data/ssh-state.tmp data/ssh-state
}

ssh_apply() {
  mkdir -p data
  exec 9>/run/bcloud-ssh.lock; flock -w 30 9 || return 0
  local mode="" until="" now reason="" ports plist p running since
  now="$(date +%s)"
  mapfile -t ports < <(ssh_ports); plist="$(IFS=,; echo "${ports[*]}")"
  # переключать умеем только при включённом ufw (bcloud harden)
  if [[ ! -f data/.hardened ]] || ! command -v ufw >/dev/null || ! ufw status 2>/dev/null | grep -q "Status: active"; then
    ssh_state_write false true "$plist" ""; return 0
  fi
  if [[ -f data/ssh-mode ]]; then
    mode="$(sed -n 's/.*"mode" *: *"\([a-z]*\)".*/\1/p' data/ssh-mode)"
    until="$(sed -n 's/.*"until" *: *\([0-9]*\).*/\1/p' data/ssh-mode)"
  fi
  if [[ "$mode" == open && -n "$until" ]] && (( now >= until )); then
    mode=closed; reason=timer; ssh_want_write closed timer
  fi
  if [[ "$mode" == closed ]]; then   # аварийно: бот лежит — открываем, иначе не останется способа открыть
    running="$(docker inspect -f '{{.State.Running}}' "$(compose ps -q bot 2>/dev/null | head -1)" 2>/dev/null || true)"
    if [[ "$running" == true ]]; then rm -f data/.ssh-bot-down
    else
      [[ -f data/.ssh-bot-down ]] || echo "$now" > data/.ssh-bot-down
      since="$(cat data/.ssh-bot-down 2>/dev/null || echo "$now")"
      if (( now - since >= SSH_DOWN_LIMIT )); then
        mode=open; reason=bot_down; ssh_want_write open bot_down; rm -f data/.ssh-bot-down
        logger -t bcloud "бот не работает 15 минут — SSH открыт аварийно"
      fi
    fi
  fi
  case "$mode" in
    closed)
      for p in "${ports[@]}"; do
        ufw delete allow "${p}/tcp" >/dev/null 2>&1 || true
        ufw delete allow "${p}" >/dev/null 2>&1 || true
        [[ "$p" == 22 ]] && { ufw delete allow OpenSSH >/dev/null 2>&1 || true; }
      done ;;
    open)
      ssh_is_open "${ports[@]}" || for p in "${ports[@]}"; do ufw allow "${p}/tcp" comment 'SSH' >/dev/null; done ;;
  esac
  # причину (время вышло / бот не работал) помним, пока админ сам не выберет режим
  if [[ -z "$reason" ]]; then
    reason="$(sed -n 's/.*"by":"\(timer\|bot_down\)".*/\1/p' data/ssh-mode 2>/dev/null || true)"
  fi
  # без файла режима ничего не меняем — только сообщаем боту, как сейчас
  if ssh_is_open "${ports[@]}"; then ssh_state_write true true "$plist" "$reason"
  else ssh_state_write true false "$plist" "$reason"; fi
}

ssh_cmd() {  # bcloud ssh open|close|status — на случай, если вы в консоли VNC
  case "${1:-status}" in
    open)  ssh_want_write open cli; ssh_apply; ok "SSH открыт (порт: $(ssh_ports | paste -sd,))" ;;
    close) ssh_want_write closed cli; ssh_apply
           mapfile -t ps < <(ssh_ports)
           ssh_is_open "${ps[@]}" && warn "Не удалось закрыть: проверьте ufw status" || ok "SSH закрыт файрволом. Открыть: bcloud ssh open или в админке" ;;
    status) mapfile -t ps < <(ssh_ports)
            ssh_is_open "${ps[@]}" && ok "SSH открыт (порт: $(ssh_ports | paste -sd,))" || warn "SSH закрыт файрволом. Открыть: bcloud ssh open" ;;
    *) die "bcloud ssh open | close | status" ;;
  esac
}

security_status() {
  say "${C_B}Файрвол${C_0}"; ufw status 2>/dev/null | sed -n '1,12p' || warn "UFW не установлен — bcloud harden"
  say; say "${C_B}fail2ban (SSH)${C_0}"
  if command -v fail2ban-client >/dev/null; then fail2ban-client status sshd 2>/dev/null | grep -E 'Currently|Total' || warn "fail2ban не запущен"; else warn "fail2ban не установлен — bcloud harden"; fi
  say; say "${C_B}SSH${C_0}"
  sshd_conf | grep -E '^(port|passwordauthentication|permitrootlogin|maxauthtries) ' || true
  [[ "$(sshd_conf | awk '/^passwordauthentication /{print $2}')" == "yes" ]] && warn "Вход по паролю разрешён: настройте SSH-ключ и запустите bcloud harden"
  say; say "${C_B}Доступ по SSH${C_0}"
  mapfile -t ps < <(ssh_ports)
  ssh_is_open "${ps[@]}" && ok "Открыт — закрыть можно в админке или bcloud ssh close" || warn "Закрыт файрволом — открыть: bcloud ssh open"
  say; say "${C_B}Обновления безопасности${C_0}"
  grep -q 'Unattended-Upgrade "1"' /etc/apt/apt.conf.d/20auto-upgrades 2>/dev/null && ok "Автообновления включены" || warn "Автообновления выключены"
}

usage() {
  cat <<EOF
${C_B}bcloud${C_0} — управление Bobr Cloud

  bcloud update    обновить из GitHub, пересобрать и перезапустить
  bcloud restart   перезапустить бота
  bcloud logs      логи бота (выход — Ctrl+C)
  bcloud status    состояние сервисов и версия
  bcloud backup    резервная копия базы и настроек в /root/bcloud-backups
  bcloud restore Ф восстановить базу из копии (файл из Telegram *.db.gz или bot.db; зашифрованную *.bcb — в админке)
  bcloud harden    защитить сервер: файрвол, fail2ban, SSH, автообновления
  bcloud security  состояние защиты: файрвол, блокировки, вход по паролю
  bcloud ssh open|close  открыть или закрыть вход по SSH (то же, что переключатель в админке)
  bcloud vnc ДОМЕН консоль VNC под своим поддоменом (bcloud vnc off — выключить)
  bcloud api-token токен служебного API для своих ботов (new — выпустить новый, off — выключить)
  bcloud site      сайты других программ за HTTPS bcloud (bcloud site add ИМЯ ДОМЕН АДРЕС)
  bcloud setup     повторная настройка (токен, домен, ключи)
  bcloud help      эта справка
EOF
}

case "${1:-install}" in
  update)
    if [ -d .git ] && command -v git >/dev/null; then
      before="$(git rev-parse --short HEAD 2>/dev/null || true)"
      # не зависим от настроек отслеживания ветки: явно берём origin/main
      git fetch -q origin main && git merge -q --ff-only origin/main \
        || die "Не удалось обновить из git — проверьте локальные изменения (git status)"
      after="$(git rev-parse --short HEAD)"
      if [[ "$before" == "$after" ]]; then ok "Уже последняя версия ($after)"; else ok "Код обновлён: $before → $after"; fi
      # дальше — уже свежей версией скрипта
      exec ./install.sh _rebuild "$before"
    fi
    fix_perms; compose up -d --build; install_cli; ok "Обновлено"; exit 0 ;;
  _rebuild)
    # свой домен консоли: пересобираем Caddyfile, чтобы исправления прокси приходили с обновлением
    vd="$(env_get VNC_DOMAIN)"
    ls sites/*.caddy >/dev/null 2>&1 && extra=1 || extra=""
    if [[ -n "$vd" || -n "$extra" ]]; then write_caddyfile "$(main_domain)" "$vd"; fi
    deploy "${2:-}"
    [[ -n "$vd" || -n "$extra" ]] && { compose up -d --force-recreate caddy >/dev/null 2>&1 || compose restart caddy; }
    install_cli; ok "Обновлено и перезапущено"; exit 0 ;;
  _auto)  # таймер раз в час или «Обновить сейчас»: новая версия + готовый образ + бот говорит «пора» → обновиться
    [[ -d .git ]] || exit 0
    now=""; [[ -f data/update-now ]] && { now="--now"; rm -f data/update-now; }   # убрать сразу: иначе path-юнит сработает снова
    git fetch -q origin main 2>/dev/null || exit 0
    before="$(git rev-parse HEAD)"; after="$(git rev-parse origin/main)"
    [[ "$before" == "$after" ]] && exit 0
    git merge-base --is-ancestor HEAD origin/main || exit 0   # локальные правки — только вручную
    repo="$(gh_repo)"; [[ -n "$repo" ]] || exit 0
    docker pull -q "ghcr.io/${repo,,}:sha-$after" >/dev/null 2>&1 || exit 0   # тесты ещё идут или не прошли
    compose exec -T bot python -m app.selfupdate check $now >/dev/null 2>&1 || exit 0
    git merge -q --ff-only origin/main || exit 1
    exec ./install.sh _rebuild "${before:0:7}" ;;
  restart) compose restart bot; ok "Бот перезапущен"; exit 0 ;;
  logs)    compose logs -f --tail=100 bot; exit 0 ;;
  status)
    compose ps
    [ -d .git ] && say "Версия: $(git log -1 --format='%h от %cd' --date=format:'%d.%m.%Y %H:%M' 2>/dev/null)"
    exit 0 ;;
  backup)
    mkdir -p /root/bcloud-backups
    f="/root/bcloud-backups/bcloud-$(date +%Y%m%d-%H%M%S).tar.gz"
    # база в режиме WAL: сначала сливаем журнал в bot.db, чтобы в архиве был цельный файл
    compose exec -T bot python -c "import sqlite3; sqlite3.connect('/srv/data/bot.db').execute('PRAGMA wal_checkpoint(TRUNCATE)')" >/dev/null 2>&1 || true
    tar -czf "$f" data .env $( [ -f Caddyfile ] && echo Caddyfile ) 2>/dev/null || die "Не удалось создать копию"
    chmod 600 "$f"
    ls -1t /root/bcloud-backups/bcloud-*.tar.gz | tail -n +11 | xargs -r rm -f  # храним 10 последних
    ok "Копия: $f"; exit 0 ;;
  restore)
    f="${2:-}"
    [[ -n "$f" ]] || die "Укажите файл: bcloud restore /root/bcloud-20261026-1200.db.gz"
    [[ "$f" = /* ]] || f="$CALLER_PWD/$f"
    [[ -f "$f" ]] || die "Файл не найден: $f"
    tmp="$(mktemp)"
    if [[ "$f" == *.gz ]]; then gzip -dc "$f" > "$tmp" || die "Файл повреждён"; else cp "$f" "$tmp"; fi
    head -c 15 "$tmp" | grep -q "SQLite format 3" || { rm -f "$tmp"; die "Это не файл базы SQLite"; }
    read -r -p "Текущая база будет заменена (её копия сохранится). Продолжить? [y/N] " a
    [[ "$a" =~ ^[yYдД] ]] || { rm -f "$tmp"; say "Отменено"; exit 0; }
    # база в режиме WAL: свежие изменения сливаем в файл, иначе они пропадут из сохранённой прежней базы
    compose exec -T bot python -c "import sqlite3; sqlite3.connect('/srv/data/bot.db').execute('PRAGMA wal_checkpoint(TRUNCATE)')" >/dev/null 2>&1 || true
    compose stop bot
    mkdir -p data
    keep="data/bot.db.before-restore-$(date +%Y%m%d-%H%M%S)"
    [[ -f data/bot.db ]] && cp data/bot.db "$keep"
    for x in -wal -shm; do [[ -f "data/bot.db$x" ]] && mv "data/bot.db$x" "$keep$x"; done
    mv "$tmp" data/bot.db
    fix_perms
    compose start bot
    ok "База восстановлена. Если копия из Telegram — введите заново ключи ЮKassa и «Мой налог» в админке."
    exit 0 ;;
  harden)   harden; exit 0 ;;
  security) security_status; exit 0 ;;
  ssh)      ssh_cmd "${2:-status}"; exit 0 ;;
  _ssh)     ssh_apply; exit 0 ;;
  vnc)      vnc_domain_cmd "${2:-}"; exit 0 ;;
  api-token) api_token_cmd "${2:-}"; exit 0 ;;
  site)     site_cmd "${2:-}" "${3:-}" "${4:-}" "${5:-}"; exit 0 ;;
  help|-h|--help) usage; exit 0 ;;
  setup|install) ;;
  *) usage; die "Неизвестная команда: $1" ;;
esac

# ───────── значения по умолчанию из прошлой установки ─────────
declare -A V
if [[ -f .env ]]; then
  while IFS='=' read -r k v; do
    [[ -z "$k" || "$k" == \#* ]] && continue
    v="${v#\'}"; v="${v%\'}"; V["$k"]="$v"
  done < .env
  warn "Найден .env — Enter оставит текущее значение."
fi

# ввод: ask ИМЯ "Вопрос" [secret]
ask() {
  local name="$1" q="$2" secret="${3:-}" cur="${V[$1]:-}" shown="" ans=""
  if [[ -n "$cur" ]]; then
    if [[ -n "$secret" ]]; then shown=" [оставить текущее]"; else shown=" [$cur]"; fi
  fi
  while true; do
    if [[ -n "$secret" ]]; then
      read -rs -p "$q$shown: " ans </dev/tty || true; echo
    else
      read -r -p "$q$shown: " ans </dev/tty || true
    fi
    ans="${ans:-$cur}"
    [[ "$ans" == *"'"* ]] && { warn "Символ ' не поддерживается, повторите."; continue; }
    V["$name"]="$ans"; return
  done
}
yesno() { local a; read -r -p "$1 [y/N]: " a </dev/tty || true; [[ "$a" =~ ^[YyДд] ]]; }

say "${C_B}══ Установка VPS-бота ══${C_0}"

# ───────── Docker ─────────
if ! command -v docker >/dev/null 2>&1; then
  say "Устанавливаю Docker…"
  command -v curl >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq curl ca-certificates; }
  curl -fsSL https://get.docker.com | sh >/dev/null
fi
docker compose version >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq docker-compose-plugin; }
systemctl enable --now docker >/dev/null 2>&1 || true
ok "Docker готов"

command -v curl >/dev/null 2>&1 || apt-get install -y -qq curl >/dev/null
command -v openssl >/dev/null 2>&1 || apt-get install -y -qq openssl >/dev/null

# ───────── Telegram ─────────
say; say "${C_B}1/3 Telegram${C_0}  (токен бота — у @BotFather, ваш ID — у @userinfobot)"
while true; do
  ask BOT_TOKEN "Токен бота" secret
  r=$(curl -fsS "https://api.telegram.org/bot${V[BOT_TOKEN]}/getMe" 2>/dev/null || true)
  if [[ "$r" == *'"ok":true'* ]]; then ok "Бот: @$(sed -n 's/.*"username":"\([^"]*\)".*/\1/p' <<<"$r")"; break; fi
  warn "Токен не подошёл, попробуйте ещё раз."; V[BOT_TOKEN]=""
done
while true; do
  ask ADMIN_IDS "Telegram ID администратора (несколько — через запятую)"
  [[ "${V[ADMIN_IDS]}" =~ ^[0-9]+(,[0-9]+)*$ ]] && break
  warn "Нужны только цифры, через запятую."; V[ADMIN_IDS]=""
done
ask SUPPORT_USERNAME "Username поддержки без @ (можно пропустить)"

# ───────── Домен ─────────
say; say "${C_B}2/3 Домен${C_0}  (A-запись домена должна указывать на IP этого сервера; нужен для HTTPS)"
SERVER_IP=$(curl -fsS -4 https://api.ipify.org 2>/dev/null || curl -fsS -4 https://ifconfig.me 2>/dev/null || echo "")
[[ -n "$SERVER_IP" ]] && say "IP этого сервера: $SERVER_IP"
while true; do
  ask DOMAIN "Домен (например bot.example.com)"
  d="${V[DOMAIN]#https://}"; d="${d%%/*}"; V[DOMAIN]="$d"
  [[ "$d" =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]] || { warn "Похоже на неверный домен."; V[DOMAIN]=""; continue; }
  RES=$(getent ahostsv4 "$d" 2>/dev/null | awk '{print $1; exit}' || true)
  if [[ -n "$SERVER_IP" && "$RES" == "$SERVER_IP" ]]; then ok "DNS указывает на этот сервер"; break; fi
  warn "Домен сейчас резолвится в «${RES:-ничего}», а не в $SERVER_IP. Без этого HTTPS не получится."
  yesno "Продолжить всё равно?" && break
  V[DOMAIN]=""
done

# ───────── Astra ─────────
say; say "${C_B}3/3 Astra VPS${C_0}  (API-ключ: t.me/astravpsbot?start=reseller)"
while true; do
  ask ASTRA_API_KEY "API-ключ реселлера" secret
  r=$(curl -fsS -H "Authorization: Bearer ${V[ASTRA_API_KEY]}" "https://astravps.co/api/reseller/v1/balance" 2>/dev/null || true)
  if [[ "$r" == *balance_rub* ]]; then
    ok "Ключ верный. Баланс Astra: $(sed -n 's/.*"balance_rub": *\([0-9.]*\).*/\1/p' <<<"$r") ₽, скидка: $(sed -n 's/.*"discount_pct": *\([0-9.]*\).*/\1/p' <<<"$r")%"; break
  fi
  warn "Ключ не подошёл."; V[ASTRA_API_KEY]=""
done

# ───────── Файлы ─────────
[[ -n "${V[WEBHOOK_SECRET]:-}" ]] || V[WEBHOOK_SECRET]=$(openssl rand -hex 16)
umask 077
cat > .env <<EOF
BOT_TOKEN='${V[BOT_TOKEN]}'
ADMIN_IDS='${V[ADMIN_IDS]}'
SUPPORT_USERNAME='${V[SUPPORT_USERNAME]:-}'
PUBLIC_URL='https://${V[DOMAIN]}'
WEBHOOK_SECRET='${V[WEBHOOK_SECRET]}'
ASTRA_API_KEY='${V[ASTRA_API_KEY]}'
ASTRA_BASE_URL='https://astravps.co/api/reseller/v1'
YOOKASSA_SHOP_ID='${V[YOOKASSA_SHOP_ID]:-}'
YOOKASSA_SECRET_KEY='${V[YOOKASSA_SECRET_KEY]:-}'
NALOG_INN='${V[NALOG_INN]:-}'
NALOG_PASSWORD='${V[NALOG_PASSWORD]:-}'
VNC_DOMAIN='${V[VNC_DOMAIN]:-}'
BOBR_IMAGE='${V[BOBR_IMAGE]:-}'
EOF
chmod 600 .env
write_caddyfile "${V[DOMAIN]}" "${V[VNC_DOMAIN]:-}"
mkdir -p data
ok "Конфигурация записана (.env, Caddyfile)"

# фаервол
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; ok "ufw: открыты 80 и 443"
fi
if ss -ltn 2>/dev/null | grep -E ':(80|443)\s' | grep -qv docker; then
  if ! docker ps --format '{{.Ports}}' | grep -qE ':(80|443)->'; then
    warn "Порты 80/443 заняты другим сервисом (nginx/apache?). Освободите их, иначе HTTPS не поднимется."
  fi
fi

# ───────── Запуск ─────────
say; say "Запускаю (первый раз 1–3 минуты)…"
deploy
install_cli

say "Жду, пока сервис ответит по HTTPS…"
up=""
for _ in $(seq 1 45); do
  if curl -fsS -m 5 "https://${V[DOMAIN]}/paid" >/dev/null 2>&1; then up=1; break; fi
  sleep 4
done

say
if [[ -n "$up" ]]; then ok "Сервис работает: https://${V[DOMAIN]}"; else
  warn "HTTPS ещё не отвечает. Частые причины: DNS не обновился, закрыты порты 80/443."
  warn "Логи: bcloud logs"
fi

cat <<EOF

${C_B}Готово. Дальше всё настраивается в Telegram:${C_0}
 1. Откройте бота, отправьте /start и нажмите «⚙️ Админка».
 2. Раздел «Интеграции»:
      • ЮKassa: shopId и секретный ключ, «Сохранить и проверить».
        Там же показан URL уведомлений для кабинета ЮKassa (события payment.succeeded и payment.canceled).
      • «Мой налог»: ИНН и пароль (по желанию).
 3. Там же наценка и остальные параметры.
Клиентский кабинет — кнопка «Кабинет» в боте.

Управление: bcloud update · restart · logs · status · backup · setup (bcloud help — подробнее)
EOF
