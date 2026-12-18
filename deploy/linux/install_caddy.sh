#!/bin/bash
# Caddy: служба-прокси перед дашбордом. Ставится всегда, режим зависит от .env.
#
#   sudo deploy/linux/install_caddy.sh /home/prime_admin/prime-monitor
#   sudo deploy/linux/install_caddy.sh --remove
#
# Режимы (по .env проекта):
#   PRIME_DOMAIN и пароль заданы  → https://prime.<домен> с сертификатом Let's Encrypt;
#   домена нет, пароль задан       → http://<адрес>:80 для домашней сети, без HTTPS;
#   пароля нет                     → дашборд наружу не отдаётся, на :80 заглушка 503.
# PRIME_SUBDOMAIN меняет поддомен (по умолчанию prime), PRIME_ACME_EMAIL необязателен.
#
# Streamlit слушает только 127.0.0.1:8501, наружу торчит один Caddy.
# Для доступа извне нужны DNS и проброс 80/443: deploy/README.md, 2.6г.
# Повторный запуск обновляет Caddyfile и перечитывает настройки.

set -euo pipefail
# если что-то упадёт, сказать, где именно, а не завершиться молча
trap 'echo "ОШИБКА: строка $LINENO, команда «$BASH_COMMAND», код $?" >&2' ERR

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
# Значение из .env или пустая строка. «|| true»: grep без совпадения возвращает 1,
# и с set -e -o pipefail скрипт молча завершился бы на первой пустой переменной.
env_val() { { grep "^$1=" "$ENV_FILE" || true; } | tail -1 | cut -d= -f2- | sed "s/^['\"]//; s/['\"]\$//; s/\r\$//"; }

DOMAIN="$(env_val PRIME_DOMAIN)"
SUB="$(env_val PRIME_SUBDOMAIN)"; SUB="${SUB:-prime}"
EMAIL="$(env_val PRIME_ACME_EMAIL)"
PASSWORD_SET=0; [ -n "$(env_val PRIME_DASHBOARD_PASSWORD)" ] && PASSWORD_SET=1

if ! command -v caddy >/dev/null; then
    echo "Ставлю Caddy из репозитория Ubuntu"
    apt-get update -qq
    apt-get install -y -qq caddy
fi
echo "Caddy: $(caddy version | head -1)"
mkdir -p /var/log/caddy
chown caddy:caddy /var/log/caddy 2>/dev/null || true

LOG_BLOCK='	log {
		output file /var/log/caddy/prime-access.log {
			roll_size 10mb
			roll_keep 5
		}
	}'
PROXY_BLOCK='	encode gzip
	# дашборд Streamlit, слушает только 127.0.0.1 (.streamlit/config.toml)
	reverse_proxy 127.0.0.1:8501'

{
    echo "# Создано deploy/linux/install_caddy.sh, правки вручную перезапишутся."
    if [ -n "$DOMAIN" ] && [ "$PASSWORD_SET" -eq 1 ]; then
        MODE="https://$SUB.$DOMAIN (сертификат Let's Encrypt)"
        [ -n "$EMAIL" ] && printf '{\n\temail %s\n}\n' "$EMAIL"
        cat <<CADDY_EOF
$SUB.$DOMAIN {
$PROXY_BLOCK
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "no-referrer"
		-Server
	}
$LOG_BLOCK
}
CADDY_EOF
    elif [ "$PASSWORD_SET" -eq 1 ]; then
        MODE="http на порту 80, только домашняя сеть (PRIME_DOMAIN не задан)"
        cat <<CADDY_EOF
{
	auto_https off
}
:80 {
$PROXY_BLOCK
$LOG_BLOCK
}
CADDY_EOF
    else
        MODE="заглушка 503: дашборд наружу не отдаётся, пока нет PRIME_DASHBOARD_PASSWORD"
        cat <<CADDY_EOF
{
	auto_https off
}
:80 {
	respond "PRIME: dashboard is closed until PRIME_DASHBOARD_PASSWORD is set" 503
}
CADDY_EOF
    fi
} > /etc/caddy/Caddyfile.new

caddy validate --config /etc/caddy/Caddyfile.new --adapter caddyfile >/dev/null
mv /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile
systemctl enable --quiet caddy
systemctl reload caddy 2>/dev/null || systemctl restart caddy
sleep 2
echo "Служба caddy: $(systemctl is-active caddy), при загрузке: $(systemctl is-enabled caddy)"
echo "Режим: $MODE"
echo "Журнал: journalctl -u caddy -f, доступ: /var/log/caddy/prime-access.log"
