#!/bin/bash
# Один запуск по расписанию: prime report --next.
#
# Его вызывают cron (Linux) и launchd (macOS). Скрипт:
#   1. переходит в папку проекта (cron и launchd стартуют из домашней папки);
#   2. не даёт двум запускам идти одновременно;
#   3. пишет начало и конец запуска в logs/cron.log;
#   4. если запуск упал так, что prime не смог сообщить сам (код не 1),
#      отправляет сообщение в Telegram (deploy/notify_failure.py);
#      выходит с тем же ненулевым кодом.
#
# Путь к uv берётся из переменной UV, иначе ищется в ~/.local/bin и PATH.
# Пример строки crontab:
#   15 6 * * * /home/prime/prime-monitor/deploy/run.sh

set -u

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR" || exit 2

UV="${UV:-}"
if [ -z "$UV" ]; then
    if [ -x "$HOME/.local/bin/uv" ]; then
        UV="$HOME/.local/bin/uv"
    else
        UV="$(command -v uv || true)"
    fi
fi

mkdir -p logs
CRON_LOG="logs/cron.log"
LOCK_DIR="logs/.run.lock"
HOST="$(hostname -s 2>/dev/null || hostname)"

stamp() { date '+%Y-%m-%d %H:%M:%S %z'; }

if [ -z "$UV" ] || [ ! -x "$UV" ]; then
    echo "$(stamp) FAIL uv не найден, задайте путь в переменной UV" >> "$CRON_LOG"
    exit 2
fi

# Блокировка через mkdir работает и на Linux, и на macOS (там нет flock).
# Если предыдущий запуск ещё идёт, этот просто пропускаем.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    # Защита от «вечной» блокировки после выключения питания посреди запуска.
    if [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +180 2>/dev/null)" ]; then
        rmdir "$LOCK_DIR" 2>/dev/null
        mkdir "$LOCK_DIR" 2>/dev/null || exit 0
        echo "$(stamp) WARN снята старая блокировка (старше 3 часов)" >> "$CRON_LOG"
    else
        echo "$(stamp) SKIP предыдущий запуск ещё идёт" >> "$CRON_LOG"
        exit 0
    fi
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null' EXIT

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%S')"
echo "$(stamp) START host=$HOST" >> "$CRON_LOG"

# Подробности пишет сам prime в logs/prime.log (без секретов).
# Сюда попадает только то, что ушло в консоль, на случай падения до журнала.
"$UV" run --frozen prime report --next >> "$CRON_LOG" 2>&1
CODE=$?

if [ "$CODE" -eq 0 ]; then
    echo "$(stamp) OK" >> "$CRON_LOG"
    exit 0
fi

echo "$(stamp) FAIL code=$CODE" >> "$CRON_LOG"
# Код 1: prime сам поймал сбой и уже отправил алёрт во все чаты (prime/notify/failure.py).
# Другие коды (2: ошибка настроек, 137: процесс убит, сбой uv) prime сообщить не мог,
# поэтому сообщаем отсюда.
if [ "$CODE" -ne 1 ]; then
    "$UV" run --no-project --quiet python deploy/notify_failure.py \
        --code "$CODE" --since "$START_TS" --host "$HOST" >> "$CRON_LOG" 2>&1 \
        || echo "$(stamp) WARN сообщение о сбое не отправлено" >> "$CRON_LOG"
fi
exit "$CODE"
