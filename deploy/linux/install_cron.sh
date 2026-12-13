#!/bin/bash
# Добавить prime report --next в crontab текущего пользователя (сервер на Linux).
#
#   deploy/linux/install_cron.sh               раз в сутки в 06:15 по времени сервера
#   deploy/linux/install_cron.sh --at 7:30     раз в сутки в 07:30
#   deploy/linux/install_cron.sh --remove      убрать строку из crontab
#
# Повторный запуск не дублирует строку: старая строка с меткой prime-monitor
# заменяется новой. Чужие строки crontab не трогаются.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
TAG="# prime-monitor"
HOUR=6
MINUTE=15
REMOVE=0

while [ $# -gt 0 ]; do
    case "$1" in
        --at)
            case "$2" in *:*) MINUTE="${2##*:}" ;; *) MINUTE=0 ;; esac
            HOUR=$((10#${2%%:*})); MINUTE=$((10#$MINUTE)); shift 2 ;;
        --remove) REMOVE=1; shift ;;
        *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done

if [ "$(id -u)" -eq 0 ]; then
    echo "Ставьте расписание от пользователя системы (например, prime), не от root." >&2
    exit 1
fi

CURRENT="$(crontab -l 2>/dev/null | grep -v "$TAG" || true)"

if [ "$REMOVE" -eq 1 ]; then
    printf '%s\n' "$CURRENT" | sed '/^$/d' | crontab -
    echo "Строка prime-monitor убрана из crontab."
    exit 0
fi

UV="$HOME/.local/bin/uv"
[ -x "$UV" ] || UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
    echo "uv не найден. Поставьте: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi
for f in .env config.toml; do
    [ -f "$PROJECT_DIR/$f" ] || { echo "Нет файла $PROJECT_DIR/$f" >&2; exit 1; }
done
chmod 600 "$PROJECT_DIR/.env"
chmod +x "$PROJECT_DIR/deploy/run.sh"

LINE="$MINUTE $HOUR * * * UV=$UV $PROJECT_DIR/deploy/run.sh $TAG"
{ printf '%s\n' "$CURRENT" | sed '/^$/d'; echo "$LINE"; } | crontab -

echo "Готово. Строка в crontab:"
echo "  $LINE"
echo
echo "Часовой пояс сервера: $(timedatectl show -p Timezone --value 2>/dev/null || date +%Z)"
echo "Проверить: crontab -l;  журнал: tail -f $PROJECT_DIR/logs/cron.log"
