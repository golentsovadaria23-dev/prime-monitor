"""Инциденты: одно событие = одно сообщение.

Правила (rules.py) каждый день заново говорят, что сейчас ненормально.
Этот модуль превращает это в события:

* Открытие. Правило сработало, а открытого инцидента с этим ключом нет:
  открываем инцидент. Только по новым инцидентам уходит сообщение и
  вызывается хук агента-расследователя.
* Без повторов. Правило сработало, а инцидент с этим ключом уже открыт:
  инцидент продолжается (still_open), повторно не пишем. Так всплеск
  отмен 22-23 августа даёт одно сообщение, а не два.
* Закрытие. Инцидент закрывается в первый достоверный день, когда его
  правило проверило метрику и не сработало, то есть метрика вернулась в норму.
  Если правило в этот день не проверялось (метрика под вопросом после
  проверок 4-9, нет значения, мало истории, правило выключено), инцидент
  продолжается: rules.evaluate отдаёт ключи проверенных правил в checked.

Почему закрываем по одному спокойному дню:
  1. Норма робастная (медиана и MAD), а k подобран так, что обычные дни
     не тревожат. Значит, день без срабатывания и есть возврат в норму,
     а не случайное затишье посреди события.
  2. Если после нормального дня метрика снова вышла за порог, это уже
     новое событие, о котором стоит написать.
  3. Чтобы ждать несколько спокойных дней, пришлось бы хранить счётчик
     в таблице incidents, а выигрыш небольшой.

Почему недостоверный день ничего не закрывает: в такой день правила не
запускаются, и пустой список аномалий значит «не знаем», а не «всё
в норме». Поэтому update_incidents принимает day_trusted, и при
day_trusted=False открытые инциденты просто продолжаются.

Параметров у этапа пока нет: params принимается ради единой подписи.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from typing import Any

from prime.types import Anomaly, Incident, IncidentUpdate


def update_incidents(
    open_incidents: Iterable[Incident],
    anomalies: Iterable[Anomaly],
    report_date: date,
    *,
    params: Mapping[str, Any] | None = None,
    day_trusted: bool = True,
    checked: Iterable[str] | None = None,
) -> IncidentUpdate:
    """Этап «Инциденты»: что открыть, что закрыть, что продолжается.

    open_incidents: открытые инциденты из хранилища (storage.open_incidents).
    anomalies: срабатывания правил за этот день.
    day_trusted: прошли ли проверки дня 1-3. В недостоверный день ничего
    не открывается и не закрывается.
    checked: ключи правил, которые в этот день сравнили с нормой
    (DayResult.rules_checked). Закрываются только их инциденты, остальные
    продолжаются. None: закрывается всё, что не сработало.
    """
    by_key: dict[str, Incident] = {}
    for inc in open_incidents:
        # Открытый инцидент с ключом один (уникальный индекс в incidents),
        # но если вдруг их два, оставляем самый ранний.
        if inc.key not in by_key or inc.opened_on < by_key[inc.key].opened_on:
            by_key[inc.key] = inc

    if not day_trusted:
        return IncidentUpdate(still_open=list(by_key.values()))

    fired: dict[str, Anomaly] = {}
    for a in anomalies:
        fired.setdefault(a.key, a)  # одно правило за день = одно событие

    opened = [
        Incident(key=a.key, metric=a.metric, opened_on=report_date, reason=a.message)
        for key, a in fired.items()
        if key not in by_key
    ]
    done = None if checked is None else set(checked)

    def back_to_norm(key: str) -> bool:
        return key not in fired and (done is None or key in done)

    still_open = [inc for key, inc in by_key.items() if not back_to_norm(key)]
    closed = [
        replace(inc, status="closed", closed_on=report_date)
        for key, inc in by_key.items()
        if back_to_norm(key)
    ]
    return IncidentUpdate(opened=opened, closed=closed, still_open=still_open)
