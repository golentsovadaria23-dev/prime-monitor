#!/bin/bash
# Развернуть или обновить сервер одной командой. Запускать от пользователя
# проекта (prime_admin), не от root; sudo спросит пароль один раз для службы бота.
#
#   deploy/linux/deploy.sh                 обновить код, cron 06:15, служба бота, проверка
#   deploy/linux/deploy.sh --at 7:30       то же, cron в 07:30
#   deploy/linux/deploy.sh --no-pull       без git pull (например, на своей ветке)
#
# Что делает по шагам:
#   1. git pull и uv sync: код и зависимости как в репозитории;
#   2. проверяет .env (есть, права 600, без виндовых концов строк);
#   3. ставит или обновляет строку cron (install_cron.sh);
#   4. останавливает бота, запущенного вручную, и ставит службу prime-bot
#      (install_bot_service.sh), либо перезапускает её, чтобы взять новый код;
#   5. запускает check_server.sh --quick.
# Повторный запуск безопасен: ничего не дублируется.

set -euo pipefail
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

step "1. Код и зависимости"
if [ "$PULL" -eq 1 ]; then git pull --ff-only; fi
git log -1 --format='%h %s'
"$UV" sync --frozen --quiet

step "2. .env"
[ -f .env ] || { echo "Нет .env: cp .env.example .env и заполните (раздел 2.4)" >&2; exit 1; }
sed -i 's/\r$//' .env
chmod 600 .env
echo ".env на месте, права 600"

step "3. Расписание (cron)"
chmod +x deploy/run.sh deploy/linux/*.sh deploy/check_server.sh
deploy/linux/install_cron.sh "${CRON_ARGS[@]}"

step "4. Бот (служба systemd)"
if pgrep -f "[b]in/prime bot" >/dev/null && ! systemctl is-active --quiet prime-bot; then
    pkill -f "[b]in/prime bot" && echo "Остановлен бот, запущенный вручную"
fi
if [ -f /etc/systemd/system/prime-bot.service ]; then
    sudo systemctl restart prime-bot && echo "Служба prime-bot перезапущена с новым кодом"
else
    sudo "$PROJECT_DIR/deploy/linux/install_bot_service.sh" "$PROJECT_DIR" "$(id -un)"
fi

step "5. Проверка"
sleep 3
deploy/check_server.sh --quick || true
