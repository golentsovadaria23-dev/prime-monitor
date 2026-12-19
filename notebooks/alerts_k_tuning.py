"""Подбор k для правил аномалий прогоном по всей истории ПРАЙМ.

Запуск (нужен .env с PRIME_DSN):

    uv run python notebooks/alerts_k_tuning.py

Это разовый анализ, а не часть ежедневного запуска: здесь один раз
забираем из ПРАЙМ дневные агрегаты за всю историю (в базе считаются,
сырые строки не выгружаются), а дальше гоняем ту же норму, что в
alerts/rules.py, для разных k. Выбираем наименьший k, при котором
обычные дни не дают тревог, а известное событие (отмены 22-23.08)
ловится. Итог переносим в config.toml, раздел [alerts].
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import text

from prime.alerts.rules import RULES, tune_k
from prime.config import get_engine

SCHEMA = "prime"

# Три отдельных запроса: каждый проходит одну таблицу и группирует по дню (UTC).
QUERIES = {
    "payments": f"""
        select (paid_at at time zone 'UTC')::date as day,
               coalesce(sum(amount) filter (where status = 'success'), 0) as revenue,
               count(*) filter (where status = 'failed')::float
                 / nullif(count(*) filter (where status in ('success', 'failed')), 0) as failed_share
        from {SCHEMA}.payments group by 1""",
    "new_subs": f"""
        select (started_at at time zone 'UTC')::date as day, count(*) as new_subs
        from {SCHEMA}.subscriptions group by 1""",
    "cancels": f"""
        select (ended_at at time zone 'UTC')::date as day, count(*) as cancels
        from {SCHEMA}.subscriptions where ended_at is not null group by 1""",
}

# Известные события, которые правило обязано поймать (даты отчёта).
EVENTS = {
    "cancels_above_norm": [date(2026, 8, 23), date(2026, 8, 24)],  # данные 22-23.08
}

# Дни, которые не считаем ни обычными, ни событием.
IGNORE = {
    # Выручка после всплеска отмен 22-23.08 падает на 10-15%: это следствие
    # события, а не обычные дни. Отчёт за 31.08 описывает 30.08, последний
    # день в базе, он загружен не полностью (выручка вдвое ниже), его
    # отсеивает проверка 2, до правил он не дойдёт.
    "revenue_below_norm": [date(2026, 8, 24) + timedelta(days=i) for i in range(8)],
}

# Тревоги считаем с 03.02.2025: платежи в базе начинаются 06.01.2025,
# раньше у нормы нет четырёх недель истории.
SINCE = date(2025, 2, 3)

def load_series() -> dict[str, dict[date, float]]:
    """{метрика: {дата отчёта: значение}}. Дата отчёта = день данных + 1."""
    series: dict[str, dict[date, float]] = {}
    with get_engine().connect() as conn:
        conn.execute(text("set statement_timeout = '120s'"))
        for name, sql in QUERIES.items():
            print(f"запрос {name} ...", flush=True)
            for row in conn.execute(text(sql)).mappings():
                for metric, value in row.items():
                    if metric != "day" and value is not None:
                        series.setdefault(metric, {})[row["day"] + timedelta(days=1)] = float(value)
    return series


def main() -> None:
    series = load_series()
    for rule in RULES:
        k, table = tune_k(
            series[rule.metric], direction=rule.direction, since=SINCE,
            events=EVENTS.get(rule.key, ()), ignore=IGNORE.get(rule.key, ()),
        )
        print(f"\n{rule.key}: выбран k = {k}")
        for row in table:
            caught = f", событий поймано {len(row.events_caught)}" if rule.key in EVENTS else ""
            sample = ", ".join(d.isoformat() for d in row.alarms[:6])
            print(f"  k={row.k:<4} тревог в обычные дни: {len(row.alarms):3}{caught}  {sample}")


if __name__ == "__main__":
    main()
