#!/bin/bash
# Поставить расписание prime report --next на macOS через launchd.
#
#   deploy/macos/install.sh                 раз в сутки в 09:00
#   deploy/macos/install.sh --at 7:30       раз в сутки в 07:30
#   deploy/macos/install.sh --every-minute  раз в минуту (показать неделю за несколько минут)
#   deploy/macos/install.sh --remove        снять расписание
#
# Запускать из той копии проекта, которую будет обрабатывать расписание.
# Она не должна лежать в «Документах», на «Рабочем столе» или в «Загрузках»:
# macOS закрывает эти папки от фоновых задач (Operation not permitted).

set -euo pipefail

LABEL="ru.hse.prime-monitor"
PROJECT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

HOUR=9
MINUTE=0
MODE="daily"

while [ $# -gt 0 ]; do
    case "$1" in
        --at)
            case "$2" in *:*) MINUTE="${2##*:}" ;; *) MINUTE=0 ;; esac
            HOUR=$((10#${2%%:*})); MINUTE=$((10#$MINUTE)); shift 2 ;;
        --every-minute) MODE="minute"; shift ;;
        --remove)
            launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
            rm -f "$PLIST"
            echo "Расписание снято."
            exit 0 ;;
        *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done

case "$PROJECT_DIR" in
    "$HOME/Desktop"*|"$HOME/Documents"*|"$HOME/Downloads"*)
        echo "Проект лежит в $PROJECT_DIR." >&2
        echo "launchd не получит доступ к этой папке (Operation not permitted)." >&2
        echo "Склонируйте проект, например, в ~/work/prime-monitor и запустите install.sh оттуда." >&2
        exit 1 ;;
esac

UV="$(command -v uv || true)"
[ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
if [ -z "$UV" ]; then
    echo "uv не найден. Поставьте: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi

for f in .env config.toml; do
    [ -f "$PROJECT_DIR/$f" ] || { echo "Нет файла $PROJECT_DIR/$f" >&2; exit 1; }
done
chmod 600 "$PROJECT_DIR/.env"
chmod +x "$PROJECT_DIR/deploy/run.sh"
mkdir -p "$PROJECT_DIR/logs" "$HOME/Library/LaunchAgents"

if [ "$MODE" = "minute" ]; then
    SCHEDULE="    <key>StartInterval</key>
    <integer>60</integer>"
    WHAT="раз в минуту"
else
    SCHEDULE="    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>$HOUR</integer>
        <key>Minute</key>
        <integer>$MINUTE</integer>
    </dict>"
    WHAT="каждый день в $(printf '%02d:%02d' "$HOUR" "$MINUTE")"
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$PROJECT_DIR/deploy/run.sh</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>UV</key>
        <string>$UV</string>
    </dict>
    <key>WorkingDirectory</key>
    <string>$PROJECT_DIR</string>
$SCHEDULE
    <key>StandardOutPath</key>
    <string>$PROJECT_DIR/logs/launchd.log</string>
    <key>StandardErrorPath</key>
    <string>$PROJECT_DIR/logs/launchd.log</string>
</dict>
</plist>
EOF

plutil -lint "$PLIST" >/dev/null
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"

echo "Готово: prime report --next $WHAT."
echo "Проект: $PROJECT_DIR"
echo "uv:     $UV"
echo
echo "Запустить сейчас, не дожидаясь расписания:  launchctl kickstart $DOMAIN/$LABEL"
echo "Посмотреть журнал:                          tail -f $PROJECT_DIR/logs/cron.log"
echo "Снять расписание:                           $0 --remove"
