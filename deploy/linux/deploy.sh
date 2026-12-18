#!/bin/bash
# Развернуть или обновить сервер одной командой. Запускать от пользователя
# проекта (prime_admin), не от root; sudo спросит пароль один раз для служб.
#
#   deploy/linux/deploy.sh                 обновить код, cron 06:15, службы бота и дашборда, проверка
#   deploy/linux/deploy.sh --at 7:30       то же, cron в 07:30
#   deploy/linux/deploy.sh --no-pull       без git pull (например, на своей ветке)
#
# Что делает по шагам:
#   1. git pull и uv sync: код и зависимости как в репозитории;
#   2. проверяет .env (есть, права 600, без виндовых концов строк);
#   3. ставит или обновляет строку cron (install_cron.sh);
#   4. ставит или перезапускает службы prime-bot и prime-dashboard
#      (install_services.sh); бот и дашборд, запущенные вручную, останавливает;
#   4а. ставит службу caddy перед дашбордом (install_caddy.sh): с PRIME_DOMAIN
#      это HTTPS на prime.<домен>, без него http для домашней сети;
#   5. запускает check_server.sh --quick.
# Весь вывод дублируется в logs/deploy.log: когда, кто, какой коммит, итог проверки.
# Повторный запуск безопасен: ничего не дублируется.

set -euo pipefail
# если что-то упадёт, сказать, где именно, а не завершиться молча
trap 'echo "ОШИБКА: строка $LINENO, команда «$BASH_COMMAND», код $?" >&2' ERR
PROJECT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$PROJECT_DIR"
PULL=1; CRON_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --at) CRON_ARGS=(--at "$2"); shift 2 ;;
        --no-pull) PULL=0; shift ;;
        *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done
if [ "$(id -u)" -eq 0 ]; then
    echo "Запускайте от пользователя проекта, не от root: sudo скрипт спросит сам." >&2
    exit 1
fi
UV="$HOME/.local/bin/uv"; [ -x "$UV" ] || UV="$(command -v uv)"
step() { printf '\n== %s\n' "$1"; }

# весь вывод дублируется в logs/deploy.log: когда, кто, какой коммит, итог
mkdir -p logs
exec > >(tee -a logs/deploy.log) 2>&1
echo
echo "######## deploy $(date '+%Y-%m-%d %H:%M:%S %z'), пользователь $(id -un), было: $(git log -1 --format='%h %s')"
trap 'code=$?; echo "######## deploy завершён $(date "+%H:%M:%S"), код $code"' EXIT

step "1. Код и зависимости"
if [ "$PULL" -eq 1 ]; then git pull --ff-only; fi
git log -1 --format='%h %s'
"$UV" sync --frozen --group dashboard --quiet

step "2. .env"
[ -f .env ] || { echo "Нет .env: cp .env.example .env и заполните (раздел 2.4)" >&2; exit 1; }
sed -i 's/\r$//' .env
chmod 600 .env
echo ".env на месте, права 600"

step "3. Расписание (cron)"
chmod +x deploy/run.sh deploy/linux/*.sh deploy/check_server.sh
deploy/linux/install_cron.sh "${CRON_ARGS[@]}"

step "4. Бот и дашборд (службы systemd)"
grep -q "^PRIME_DASHBOARD_PASSWORD=." .env || echo "ВНИМАНИЕ: PRIME_DASHBOARD_PASSWORD пуст, дашборд откроется без пароля"
sudo "$PROJECT_DIR/deploy/linux/install_services.sh" "$PROJECT_DIR" "$(id -un)"

step "4а. Caddy (служба перед дашбордом)"
grep -q "^PRIME_DOMAIN=." .env || echo "PRIME_DOMAIN не задан: Caddy будет отдавать дашборд по http только в домашней сети (2.6г)"
sudo "$PROJECT_DIR/deploy/linux/install_caddy.sh" "$PROJECT_DIR"

step "5. Проверка"
sleep 3
# Первый сертификат Let's Encrypt Caddy получает 10-60 секунд после запуска:
# ждём его, иначе проверка покажет FAIL, хотя всё в порядке.
domain="$(grep "^PRIME_DOMAIN=" .env | tail -1 | cut -d= -f2- || true)"
if [ -n "$domain" ]; then
    sub="$(grep "^PRIME_SUBDOMAIN=" .env | tail -1 | cut -d= -f2- || true)"; host="${sub:-prime}.$domain"
    echo "Жду сертификат для $host (до 90 секунд)"
    for _ in $(seq 1 30); do
        code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 --resolve "$host:443:127.0.0.1" "https://$host/_stcore/health" || true)"
        [ "$code" = "200" ] && { echo "HTTPS готов"; break; }
        sleep 3
    done
fi
if deploy/check_server.sh --quick; then echo "Проверка: без ошибок"; else echo "Проверка: есть ошибки (FAIL выше)"; fi
