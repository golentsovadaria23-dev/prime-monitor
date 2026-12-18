#!/bin/bash
# Проверка, что сервер настроен правильно. Ничего не меняет и в Telegram не пишет.
#
#   deploy/check_server.sh            все проверки
#   deploy/check_server.sh --quick    без тестов кода и без запроса к базе ПРАЙМ
#
# Каждая строка: OK, WARN (работает, но стоит доделать) или FAIL (не работает).
# Значения секретов не печатаются.

set -u
cd "$(dirname "$0")/.." || exit 2
QUICK=0; [ "${1:-}" = "--quick" ] && QUICK=1
UV="${UV:-$HOME/.local/bin/uv}"; [ -x "$UV" ] || UV="$(command -v uv || true)"
FAILS=0; WARNS=0
ok()   { printf 'OK    %s\n' "$1"; }
warn() { printf 'WARN  %s\n' "$1"; WARNS=$((WARNS+1)); }
fail() { printf 'FAIL  %s\n' "$1"; FAILS=$((FAILS+1)); }
env_val() { grep "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | sed "s/^['\"]//; s/['\"]$//"; }

echo "== Система"
tz="$(timedatectl show -p Timezone --value 2>/dev/null)"
[ "$tz" = "Europe/Moscow" ] && ok "часовой пояс $tz" || warn "часовой пояс $tz (cron ждёт Europe/Moscow)"
[ "$(systemctl is-enabled sleep.target 2>/dev/null)" = "masked" ] && ok "сон отключён" || warn "сон не отключён (systemctl mask sleep.target ...)"
free_gb="$(df -BG --output=avail / | tail -1 | tr -dc 0-9)"
[ "${free_gb:-0}" -ge 3 ] && ok "свободно на диске ${free_gb} ГБ" || warn "мало места на диске: ${free_gb} ГБ"
[ -n "$UV" ] && ok "uv: $("$UV" --version)" || fail "uv не найден"

echo "== Проект"
ok "ветка $(git rev-parse --abbrev-ref HEAD), коммит $(git log -1 --format='%h %cd' --date=format:'%d.%m %H:%M')"
git fetch -q origin 2>/dev/null && behind="$(git rev-list --count HEAD..origin/main 2>/dev/null || echo 0)"
[ "${behind:-0}" -eq 0 ] && ok "код не отстаёт от origin/main" || warn "отстаёт от origin/main на $behind коммитов (git pull)"

echo "== .env"
if [ ! -f .env ]; then fail "нет .env (cp .env.example .env)"; else
    perm="$(stat -c %a .env)"; [ "$perm" = "600" ] && ok "права .env 600" || fail "права .env $perm, нужно 600 (chmod 600 .env)"
    grep -q $'\r' .env && fail ".env с виндовыми концами строк (sed -i 's/\\r\$//' .env)" || ok ".env без виндовых концов строк"
    dsn="$(env_val PRIME_DSN)"
    if [ -z "$dsn" ]; then fail "PRIME_DSN пуст"; elif [[ "$dsn" == *ЛОГИН* ]]; then fail "PRIME_DSN всё ещё пример из шаблона"; else ok "PRIME_DSN задан"; fi
    [ -n "$(env_val TELEGRAM_BOT_TOKEN)" ] && ok "TELEGRAM_BOT_TOKEN задан" || fail "TELEGRAM_BOT_TOKEN пуст"
    chats="$(env_val TELEGRAM_CHAT_IDS)"
    [ -n "$chats" ] && ok "TELEGRAM_CHAT_IDS: $chats" || warn "TELEGRAM_CHAT_IDS пуст: сводки некуда отправлять (2.4а)"
    [ -n "$(env_val CH_HOST)" ] && ok "ClickHouse задан (CH_HOST)" || warn "CH_HOST пуст: все запросы пойдут в PostgreSQL"
fi

echo "== Telegram"
"$UV" run --frozen --quiet python - <<'PY' 2>/dev/null
import os, httpx
from prime.settings import load_secrets
s = load_secrets()
try:
    r = httpx.get(f"https://api.telegram.org/bot{s.telegram_token}/getMe", timeout=15).json()
    print(("OK    токен рабочий, бот @" + r["result"]["username"]) if r.get("ok") else "FAIL  Telegram не принял токен")
except Exception as e:
    print(f"FAIL  Telegram недоступен: {type(e).__name__}")
PY

echo "== Локальная модель для агента"
base="$(env_val LLM_BASE_URL)"; model="$(env_val LLM_MODEL)"
if [ -z "$base" ] || [ -z "$model" ]; then warn "LLM_BASE_URL/LLM_MODEL не заданы: агент в боте не отвечает (2.6б)"
elif curl -fsS -m 10 "${base%/}/models" | grep -q "\"$model\""; then ok "модель $model доступна на $base"
elif curl -fsS -m 10 "${base%/}/models" >/dev/null; then warn "сервер $base отвечает, но модели $model в списке нет"
else warn "сервер модели $base недоступен (запущен ли Ollama на Windows?)"; fi

echo "== Бот"
if systemctl is-active --quiet prime-bot 2>/dev/null; then ok "служба prime-bot работает"
    [ "$(systemctl is-enabled prime-bot 2>/dev/null)" = "enabled" ] && ok "prime-bot стартует при загрузке" || warn "prime-bot не включена при загрузке"
elif pgrep -f "[b]in/prime bot" >/dev/null; then warn "бот запущен вручную, службы нет (2.6а)"
else fail "бот не запущен"; fi

echo "== Дашборд"
if systemctl is-active --quiet prime-dashboard 2>/dev/null; then ok "служба prime-dashboard работает"
    [ "$(systemctl is-enabled prime-dashboard 2>/dev/null)" = "enabled" ] && ok "prime-dashboard стартует при загрузке" || warn "prime-dashboard не включена при загрузке"
elif pgrep -f "[s]treamlit run src/prime/dashboard" >/dev/null; then warn "дашборд запущен вручную, службы нет (2.6в)"
else fail "дашборд не запущен (2.6в)"; fi
code="$(curl -s -o /dev/null -w '%{http_code}' -m 10 http://127.0.0.1:8501/_stcore/health)"
if ss -ltn 2>/dev/null | grep -Eq '(0\.0\.0\.0|\[::\]|\*):8501'; then
    warn "Streamlit слушает все адреса, а должен только 127.0.0.1 (.streamlit/config.toml)"
fi
[ "$code" = "200" ] && ok "дашборд отвечает на порту 8501" || fail "дашборд не отвечает на порту 8501 (код $code)"
[ -n "$(env_val PRIME_DASHBOARD_PASSWORD)" ] && ok "пароль дашборда задан" || warn "PRIME_DASHBOARD_PASSWORD пуст: дашборд открыт всем, кто знает адрес"

echo "== Caddy (прокси перед дашбордом, 2.6г)"
if ! command -v caddy >/dev/null; then
    fail "Caddy не установлен (deploy/linux/deploy.sh поставит)"
else
    ok "Caddy установлен: $(caddy version 2>/dev/null | awk '{print $1}')"
    systemctl is-active --quiet caddy && ok "служба caddy работает" || fail "служба caddy не работает (journalctl -u caddy -n 30)"
    [ "$(systemctl is-enabled caddy 2>/dev/null)" = "enabled" ] && ok "caddy стартует при загрузке" || warn "caddy не включена при загрузке"
    domain="$(env_val PRIME_DOMAIN)"; sub="$(env_val PRIME_SUBDOMAIN)"; host="${sub:-prime}.$domain"
    if [ -z "$(env_val PRIME_DASHBOARD_PASSWORD)" ]; then
        warn "пароля дашборда нет: Caddy отдаёт заглушку 503, дашборд наружу закрыт"
    elif [ -z "$domain" ]; then
        warn "PRIME_DOMAIN пуст: только http в домашней сети, из интернета не открыть"
        hc="$(curl -s -o /dev/null -w '%{http_code}' -m 10 http://127.0.0.1/_stcore/health)"
        [ "$hc" = "200" ] && ok "Caddy отдаёт дашборд на порту 80" || fail "Caddy не отдаёт дашборд на порту 80 (код $hc)"
    else
        ok "адрес дашборда https://$host"
        ip="$(getent ahostsv4 "$host" 2>/dev/null | awk 'NR==1{print $1}')"
        [ -n "$ip" ] && ok "DNS: $host -> $ip" || fail "DNS: $host не находится (A-запись, 2.6г)"
        end="$(echo | timeout 10 openssl s_client -connect 127.0.0.1:443 -servername "$host" 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)"
        [ -n "$end" ] && ok "сертификат есть, действует до $end" || fail "сертификата нет: если Caddy запущен только что, подождите минуту и повторите; иначе DNS или порты 80/443 (journalctl -u caddy -n 50)"
        # запрос к Caddy на этой же машине: проверяет сертификат и прокси без выхода в интернет
        hc="$(curl -s -o /dev/null -w '%{http_code}' -m 15 --resolve "$host:443:127.0.0.1" "https://$host/_stcore/health")"
        [ "$hc" = "200" ] && ok "HTTPS отвечает: https://$host" || fail "https://$host не отвечает через Caddy (код $hc)"
    fi
fi

echo "== Расписание"
line="$(crontab -l 2>/dev/null | grep '# prime-monitor')"
[ -n "$line" ] && ok "cron: ${line%% *} ${line#* }" | cut -c1-60 || warn "в crontab нет строки prime-monitor (2.6)"
[ -f logs/cron.log ] && ok "последняя запись cron.log: $(tail -1 logs/cron.log)" || warn "logs/cron.log ещё нет: расписание не срабатывало"

if [ "$QUICK" -eq 0 ]; then
    echo "== Тесты кода"
    out="$("$UV" run --frozen pytest -q 2>&1 | tail -1)"
    [[ "$out" == *passed* && "$out" != *failed* ]] && ok "pytest: $out" || fail "pytest: $out"

    echo "== База ПРАЙМ"
    "$UV" run --frozen --quiet python - <<'PY' 2>/dev/null || echo "FAIL  нет подключения к PostgreSQL ПРАЙМ"
from sqlalchemy import text
from prime.settings import load_secrets
from prime.db import get_engine
with get_engine(load_secrets().require_dsn()).connect() as c:
    c.execute(text("select 1"))
print("OK    подключение к PostgreSQL ПРАЙМ")
PY
fi

echo "== Обработанные дни"
if [ -f data/prime.db ]; then
    sqlite3 data/prime.db "select 'OK    обработано дней: ' || count(*) || ', последний ' || coalesce(max(report_date),'-') from processed_days;" 2>/dev/null \
        || warn "не удалось прочитать data/prime.db (sqlite3 установлен?)"
else warn "data/prime.db ещё нет"; fi

echo
echo "Итог: ошибок $FAILS, предупреждений $WARNS"
[ "$FAILS" -eq 0 ]
