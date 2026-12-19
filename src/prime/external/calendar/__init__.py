"""Тип дня по производственному календарю России.

Источник: isdayoff.ru, открытый API без ключа.
https://isdayoff.ru/extapi/
Запрос getdata за период возвращает строку, по символу на день:
  0 — рабочий, 1 — выходной, 2 — рабочий сокращённый (предпраздничный),
  8 — праздник (нерабочий праздничный день, нужен параметр holiday=1).
Переносы выходных учтены самим источником: например, 09.03.2026 придёт как выходной.
"""

from __future__ import annotations

import urllib.parse
from datetime import date, timedelta

from prime.external.http import ExternalError, fetch

URL = "https://isdayoff.ru/api/getdata"

# Сокращённый предпраздничный день считаем рабочим: в отчёте три типа дня.
DAY_TYPES = {"0": "рабочий", "2": "рабочий", "1": "выходной", "8": "праздник"}


def fetch_day_codes(start: date, end: date, *, timeout: float = 10.0, retries: int = 3) -> dict[date, str]:
    """Коды isdayoff по дням за период [start, end] включительно."""
    query = urllib.parse.urlencode(
        {
            "date1": start.strftime("%Y%m%d"),
            "date2": end.strftime("%Y%m%d"),
            "cc": "ru",
            "pre": 1,
            "holiday": 1,
        }
    )
    raw = fetch(f"{URL}?{query}", timeout=timeout, retries=retries).decode("ascii", errors="replace").strip()
    return parse_day_codes(raw, start, end)


def parse_day_codes(raw: str, start: date, end: date) -> dict[date, str]:
    """Сопоставить строку кодов с датами. Ошибки источника (100, 101, 199) и мусор отбрасываем."""
    expected = (end - start).days + 1
    if len(raw) != expected or any(ch not in DAY_TYPES for ch in raw):
        raise ExternalError(f"isdayoff: неожиданный ответ {raw[:20]!r} на {expected} дн.")
    return {start + timedelta(days=i): ch for i, ch in enumerate(raw)}


def get_day_types(start: date, end: date, *, timeout: float = 10.0, retries: int = 3) -> dict[date, str]:
    """Тип дня («рабочий», «выходной», «праздник») для каждой даты периода одним запросом."""
    codes = fetch_day_codes(start, end, timeout=timeout, retries=retries)
    return {d: DAY_TYPES[c] for d, c in codes.items()}


def get_day_type(day: date, *, timeout: float = 10.0, retries: int = 3) -> str:
    """Тип одного дня. При недоступности источника бросает ExternalError."""
    return get_day_types(day, day, timeout=timeout, retries=retries)[day]
