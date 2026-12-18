#!/bin/bash
# Поставить службы systemd: бот (prime-bot) и дашборд (prime-dashboard).
# Обе стартуют при загрузке ВМ и перезапускаются после сбоя.
#
# Запускать через sudo, указав папку проекта и пользователя:
#   sudo deploy/linux/install_services.sh /home/prime_admin/prime-monitor prime_admin
#   sudo deploy/linux/install_services.sh /home/prime_admin/prime-monitor prime_admin bot        только бот
#   sudo deploy/linux/install_services.sh /home/prime_admin/prime-monitor prime_admin dashboard  только дашборд
#   sudo deploy/linux/install_services.sh --remove
#
# После установки:
#   systemctl status prime-bot prime-dashboard
#   journalctl -u prime-bot -f            что пишет бот
#   journalctl -u prime-dashboard -f      что пишет дашборд
# Повторный запуск перезаписывает юниты и перезапускает службы (так берётся новый код).

set -euo pipefail
# если что-то упадёт, сказать, где именно, а не завершиться молча
trap 'echo "ОШИБКА: строка $LINENO, команда «$BASH_COMMAND», код $?" >&2' ERR

if [ "$(id -u)" -ne 0 ]; then
    echo "Нужны права администратора: sudo $0 $*" >&2
    exit 1
fi

if [ "${1:-}" = "--remove" ]; then
    for s in prime-bot prime-dashboard; do
        systemctl disable --now "$s" 2>/dev/null || true
        rm -f "/etc/systemd/system/$s.service"
    done
    systemctl daemon-reload
    echo "Службы prime-bot и prime-dashboard удалены."
    exit 0
fi

PROJECT_DIR="${1:?укажите папку проекта, например /home/prime_admin/prime-monitor}"
RUN_USER="${2:-prime_admin}"
WHICH="${3:-all}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
UV="$HOME_DIR/.local/bin/uv"

[ -x "$UV" ] || { echo "Не найден $UV: поставьте uv от пользователя $RUN_USER" >&2; exit 1; }
[ -f "$PROJECT_DIR/.env" ] || { echo "Нет $PROJECT_DIR/.env" >&2; exit 1; }

write_unit() {  # имя, описание, команда
    cat > "/etc/systemd/system/$1.service" <<UNIT_EOF
[Unit]
Description=$2
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$PROJECT_DIR
ExecStart=$3
Restart=always
RestartSec=15
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT_EOF
}

SERVICES=()
if [ "$WHICH" = "all" ] || [ "$WHICH" = "bot" ]; then
    # бот, запущенный вручную, мешал бы службе (Telegram отдаёт обновления одному процессу)
    pkill -u "$RUN_USER" -f "[b]in/prime bot" 2>/dev/null && echo "Остановлен бот, запущенный вручную" || true
    write_unit prime-bot "PRIME monitor: Telegram-бот (prime bot)" "$UV run --frozen prime bot"
    SERVICES+=(prime-bot)
fi
if [ "$WHICH" = "all" ] || [ "$WHICH" = "dashboard" ]; then
    pkill -u "$RUN_USER" -f "[s]treamlit run src/prime/dashboard" 2>/dev/null && echo "Остановлен дашборд, запущенный вручную" || true
    # порт и адрес (8501, все адреса) берутся из .streamlit/config.toml
    write_unit prime-dashboard "PRIME monitor: дашборд (Streamlit)" \
        "$UV run --frozen --group dashboard streamlit run src/prime/dashboard/app.py"
    SERVICES+=(prime-dashboard)
fi

systemctl daemon-reload
for s in "${SERVICES[@]}"; do
    systemctl enable --quiet "$s"
    systemctl restart "$s"
done
sleep 5
systemctl --no-pager --lines=3 status "${SERVICES[@]}" || true
echo
echo "Готово: ${SERVICES[*]}. Журнал: journalctl -u <служба> -f"
