"""Алёрт о сбое расчёта дня: заметное сообщение во все чаты сводки.

cli.py вызывает send_failure_alert, когда prime report падает при любом
режиме (--next по расписанию, --date, --start/--end вручную). В сообщении:
дата отчёта, этап, на котором упало, коротко ошибка и что делать дальше.
Пароли и токены вырезаются (log.mask_secrets), текст ошибки обрезается.

Сам алёрт никогда не роняет программу: если Telegram недоступен, это
пишется в журнал, а код выхода остаётся кодом сбоя расчёта.
"""

from __future__ import annotations

import logging
import platform
from collections.abc import Sequence
from datetime import date, timedelta

from prime.log import mask_secrets

log = logging.getLogger(__name__)

MAX_ERROR = 300

STAGE_NAMES = {
    "key_rate": "ключевая ставка ЦБ",
    "day_type": "производственный календарь",
    "checks": "проверки качества данных",
    "metrics": "расчёт метрик",
    "factor": "факторный анализ",
    "rules": "правила алёртов",
    "incidents": "инциденты",
    "report": "сборка сводки",
    "send_report": "отправка сводки",
    "on_alert": "хук по инциденту",
    "on_data_failure": "хук по сбою данных",
    "save_day": "запись в data/prime.db",
}


def build_failure_text(
    report_date: date | None,
    error: BaseException | str,
    *,
    stage: str | None = None,
    mode: str | None = None,
    remaining: int = 0,
    host: str | None = None,
) -> str:
    """Текст алёрта. remaining: сколько дней диапазона после упавшего не посчитано."""
    if isinstance(error, BaseException):
        error_text = f"{type(error).__name__}: {error}"
    else:
        error_text = str(error)
    error_text = mask_secrets(" ".join(error_text.split()))
    if len(error_text) > MAX_ERROR:
        error_text = error_text[: MAX_ERROR - 1] + "…"

    lines = ["🚨🚨 АЛЁРТ ПРАЙМ: расчёт дня упал"]
    if report_date:
        data_day = report_date - timedelta(days=1)
        lines.append(f"Дата отчёта: {report_date:%d.%m.%Y} (данные за {data_day:%d.%m.%Y})")
    else:
        lines.append("Дата отчёта: не определена (сбой до начала расчёта)")
    if stage:
        lines.append(f"Этап: {STAGE_NAMES.get(stage, stage)} ({stage})")
    lines.append(f"Ошибка: {error_text}")
    how = {"next": "по расписанию (--next)", "date": "вручную (--date)", "range": "вручную (--start/--end)"}
    lines.append(f"Запуск: {how.get(mode or '', mode or 'неизвестно')}, сервер {host or platform.node()}")
    lines.append("")
    lines.append("Что это значит: день не отмечен обработанным, сводка за него не отправлена.")
    if remaining:
        lines.append(f"Прогон остановлен, ещё {remaining} дн. после этого не посчитаны.")
    lines.append("Что делать: посмотреть logs/prime.log и deploy/show_runs.py, исправить причину.")
    if mode == "next":
        lines.append("Следующий запуск по расписанию возьмёт этот же день снова.")
    elif report_date:
        lines.append(f"Повторить: uv run prime report --date {report_date.isoformat()}")
    return "\n".join(lines)


def send_failure_alert(text: str, *, token: str | None, chat_ids: Sequence[str]) -> int:
    """Отправить алёрт во все чаты. Возвращает, во сколько чатов дошло."""
    if not token or not chat_ids:
        log.warning("Алёрт о сбое не отправлен: нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_IDS")
        return 0
    from prime.notify.telegram import TelegramError, send_message

    delivered = 0
    for chat in chat_ids:
        try:
            send_message(token, chat, text)
            delivered += 1
        except (TelegramError, OSError) as exc:
            log.error("Алёрт о сбое не дошёл до чата %s: %s", chat, exc)
    log.info("Алёрт о сбое отправлен в %d из %d чатов", delivered, len(chat_ids))
    return delivered
