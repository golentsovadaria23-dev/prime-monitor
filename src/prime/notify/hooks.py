"""Хук по новому инциденту (доп. компонент). Заготовка.

pipeline вызывает on_alert(incident, result) один раз на каждый новый
инцидент, после отправки сводки и записи дня в data/prime.db, и только если
отправка включена (без --no-send). У инцидента к этому моменту есть id.
Пока инцидент открыт, повторно хук не вызывается.

Что должен делать хук, когда будет написан:
  1. отправить в Telegram короткое предупреждение (prime.notify.telegram);
  2. запустить агента-расследователя отдельным процессом
     (python -m prime.investigator --incident <id>), не дожидаясь его:
     расследование не должно задерживать ежедневный отчёт.

Ошибка внутри хука не должна ронять обработку дня: её стоит записать
в журнал и продолжить.
"""

from __future__ import annotations

import logging

from prime.types import DayResult, Incident

log = logging.getLogger(__name__)


def on_alert(incident: Incident, result: DayResult) -> None:
    """Реакция на новый инцидент. Пока только запись в журнал."""
    log.info("Новый инцидент %s (%s) за %s: хук ещё не реализован", incident.key, incident.metric, result.report_date)
