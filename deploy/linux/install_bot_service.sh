#!/bin/bash
# Поставить prime bot службой systemd: стартует при загрузке, перезапускается после сбоя.
#
# Запускать от администратора (через sudo), указав папку проекта и пользователя:
#   sudo deploy/linux/install_bot_service.sh /home/prime/prime-monitor prime
#   sudo deploy/linux/install_bot_service.sh --remove
#
# После установки:
#   systemctl status prime-bot          работает ли
#   journalctl -u prime-bot -f          что пишет (подробности и в logs/prime.log)
#   sudo systemctl restart prime-bot    после git pull

set -euo pipefail

UNIT=/etc/systemd/system/prime-bot.service

if [ "$(id -u)" -ne 0 ]; then
    echo "Нужны права администратора: sudo $0 $*" >&2
    exit 1
fi

if [ "${1:-}" = "--remove" ]; then
    systemctl disable --now prime-bot 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    echo "Служба prime-bot удалена."
    exit 0
fi

PROJECT_DIR="${1:?укажите папку проекта, например /home/prime/prime-monitor}"
RUN_USER="${2:-prime}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
UV="$HOME_DIR/.local/bin/uv"

[ -x "$UV" ] || { echo "Не найден $UV: поставьте uv от пользователя $RUN_USER" >&2; exit 1; }
[ -f "$PROJECT_DIR/.env" ] || { echo "Нет $PROJECT_DIR/.env" >&2; exit 1; }

cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=PRIME monitor Telegram bot (prime bot)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$PROJECT_DIR
ExecStart=$UV run --frozen prime bot
Restart=always
RestartSec=15
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT_EOF

systemctl daemon-reload
systemctl enable --now prime-bot
sleep 3
systemctl --no-pager --lines=5 status prime-bot || true
echo
echo "Готово. Журнал: journalctl -u prime-bot -f"
