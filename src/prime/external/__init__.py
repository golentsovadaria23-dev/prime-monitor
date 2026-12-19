"""Внешние источники: ключевая ставка ЦБ и тип дня по производственному календарю.

pipeline.py вызывает две функции:

    get_key_rate(report_date, store=store) -> KeyRate | None
    get_day_type(data_day, store=store)    -> "рабочий" | "выходной" | "праздник" | None

Обе никогда не падают: если источник недоступен после повторов, ошибка
пишется в журнал, а функция возвращает None. Отчёт тогда строится как
обычно, с пометкой, что внешние данные не получены.

Если передан store (локальная база data/prime.db), удачные ответы
кэшируются в таблице external и при повторном запуске сеть не нужна.
Неудачи не кэшируются: следующий запуск попробует снова.

Реализации источников лежат в подпапках cbr/ и calendar/.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date
from typing import Any

from prime.external import calendar as _calendar
from prime.external import cbr as _cbr
from prime import storage
from prime.external.http import ExternalError

from prime.types import KeyRate


log = logging.getLogger(__name__)

SOURCE_KEY_RATE = "cbr_key_rate"
SOURCE_DAY_TYPE = "calendar"

# Пометка для сводки, когда источник не ответил.
NO_DATA = "внешние данные не получены"

__all__ = ["NO_DATA", "ExternalError", "KeyRate", "get_day_type", "get_key_rate"]


def get_key_rate(
    day: date,
    *,
    store: sqlite3.Connection | None = None,
    timeout: float = 10.0,
    retries: int = 3,
) -> KeyRate | None:
    """Ключевая ставка ЦБ, действующая на дату day, с датой последнего изменения."""
    cached = _cache_get(store, SOURCE_KEY_RATE, day)
    if cached is not None:
        return KeyRate(value=float(cached["value"]), changed_on=date.fromisoformat(cached["changed_on"]))
    try:
        found = _cbr.get_key_rate(day, timeout=timeout, retries=retries)
    except ExternalError as exc:
        log.error("Ключевая ставка на %s не получена: %s", day, exc)
        return None
    if found is None:
        log.warning("Ключевой ставки на %s ещё не было", day)
        return None
    rate = KeyRate(value=found[0], changed_on=found[1])
    _cache_put(store, SOURCE_KEY_RATE, day, {"value": rate.value, "changed_on": rate.changed_on.isoformat()})
    return rate


def get_day_type(
    day: date,
    *,
    store: sqlite3.Connection | None = None,
    timeout: float = 10.0,
    retries: int = 3,
) -> str | None:
    """Тип дня по производственному календарю: «рабочий», «выходной» или «праздник»."""
    cached = _cache_get(store, SOURCE_DAY_TYPE, day)
    if cached is not None:
        return str(cached)
    try:
        day_type = _calendar.get_day_type(day, timeout=timeout, retries=retries)
    except ExternalError as exc:
        log.error("Тип дня %s не получен: %s", day, exc)
        return None
    _cache_put(store, SOURCE_DAY_TYPE, day, day_type)
    return day_type


# ---------------------------------------------------------------- кэш в data/prime.db


def _cache_get(store: sqlite3.Connection | None, source: str, day: date) -> Any | None:
    if store is None:
        return None
    return storage.get_external(store, source, day)


def _cache_put(store: sqlite3.Connection | None, source: str, day: date, payload: Any) -> None:
    if store is None:
        return
    storage.put_external(store, source, day, payload)
