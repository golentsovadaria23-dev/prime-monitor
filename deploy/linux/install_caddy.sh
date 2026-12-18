#!/bin/bash
# Открыть дашборд в интернет: Caddy как обратный прокси с автоматическим HTTPS.
#
#   sudo deploy/linux/install_caddy.sh /home/prime_admin/prime-monitor
#   sudo deploy/linux/install_caddy.sh --remove
#
# Адрес берётся из .env проекта: PRIME_DOMAIN=example.ru даёт prime.example.ru
# (поддомен можно сменить: PRIME_SUBDOMAIN=dash). Почта для Let's Encrypt
# (необязательно): PRIME_ACME_EMAIL.
#
# Caddy сам получает и продлевает сертификат Let's Encrypt. Для этого
# prime.<домен> должен указывать на ваш IP, а порты 80 и 443 из интернета
# должны доходить до ВМ (роутер → Windows → VirtualBox, deploy/README.md, 2.6г).
# Streamlit при этом слушает только 127.0.0.1:8501, наружу торчит один Caddy.
# Повторный запуск обновляет Caddyfile и перечитывает настройки.

set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Нужны права администратора: sudo $0 $*" >&2
    exit 1
fi

if [ "${1:-}" = "--remove" ]; then
    systemctl disable --now caddy 2>/dev/null || true
    echo "Caddy остановлен и выключен (пакет не удалён: apt remove caddy)."
    exit 0
fi

PROJECT_DIR="${1:?укажите папку проекта, например /home/prime_admin/prime-monitor}"
ENV_FILE="$PROJECT_DIR/.env"
[ -f "$ENV_FILE" ] || { echo "Нет $ENV_FILE" >&2; exit 1; }
env_val() { grep "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | sed "s/^['\"]//; s/['\"]\$//; s/\r\$//"; }

DOMAIN="$(env_val PRIME_DOMAIN)"
SUB="$(env_val PRIME_SUBDOMAIN)"; SUB="${SUB:-prime}"
EMAIL="$(env_val PRIME_ACME_EMAIL)"
[ -n "$DOMAIN" ] || { echo "PRIME_DOMAIN в .env пуст: дашборд в интернет не открываю." >&2; exit 1; }
[ -n "$(env_val PRIME_DASHBOARD_PASSWORD)" ] || {
    echo "PRIME_DASHBOARD_PASSWORD в .env пуст: без пароля в интернет дашборд не открываю." >&2; exit 1; }
HOST="$SUB.$DOMAIN"

if ! command -v caddy >/dev/null; then
    echo "Ставлю Caddy из репозитория Ubuntu"
    apt-get update -qq
    apt-get install -y -qq caddy
fi
caddy version

mkdir -p /var/log/caddy
chown caddy:caddy /var/log/caddy 2>/dev/null || true
GLOBAL=""
[ -n "$EMAIL" ] && GLOBAL="{
	email $EMAIL
}
"
cat > /etc/caddy/Caddyfile <<CADDY_EOF
# Создано deploy/linux/install_caddy.sh, правки вручную перезапишутся.
${GLOBAL}$HOST {
	encode gzip
	# дашборд Streamlit, слушает только 127.0.0.1 (.streamlit/config.toml)
	reverse_proxy 127.0.0.1:8501
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "no-referrer"
		-Server
	}
	log {
		output file /var/log/caddy/prime-access.log {
			roll_size 10mb
			roll_keep 5
		}
	}
}
CADDY_EOF

caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl enable --quiet caddy
systemctl reload caddy 2>/dev/null || systemctl restart caddy
sleep 3
systemctl --no-pager --lines=5 status caddy || true
echo
echo "Готово: https://$HOST → 127.0.0.1:8501"
echo "Сертификат Caddy получит сам при первом обращении, если DNS и порты 80/443 настроены."
echo "Журнал: journalctl -u caddy -f, доступ: /var/log/caddy/prime-access.log"
