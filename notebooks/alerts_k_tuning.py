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

# Ключ: дата ОТЧЁТА (данные за сутки перед ней), как в metrics_daily.
DAILY_SQL = f"""
with pay as (
    select (paid_at at time zone 'UTC')::date as day,
           coalesce(sum(amount) filter (where status = 'success'), 0) as revenue,
           count(*) filter (where status = 'failed')::float
             / nullif(count(*) filter (where status in ('success', 'failed')), 0) as failed_share
    from {SCHEMA}.payments
    group by 1
),
news as (
    select (started_at at time zone 'UTC')::date as day, count(*) as new_subs
    from {SCHEMA}.subscriptions group by 1
),
cancels as (
    select (ended_at at time zone 'UTC')::date as day, count(*) as cancels
    from {SCHEMA}.subscriptions where ended_at is not null group by 1
)
select pay.day, pay.revenue, pay.failed_share,
       coalesce(news.new_subs, 0) as new_subs,
       coalesce(cancels.cancels, 0) as cancels
from pay
left join news using (day)
left join cancels using (day)
order by pay.day
"""

# Известные события, которые правило обязано поймать (даты отчёта).
EVENTS = {
    "cancels_above_norm": [date(2026, 8, 23), date(2026, 8, 24)],  # данные 22-23.08
}


def main() -> None:
    with get_engine().connect() as conn:
        rows = conn.execute(text(DAILY_SQL)).mappings().all()

    for rule in RULES:
        series = {r["day"] + timedelta(days=1): float(r[rule.metric]) for r in rows if r[rule.metric] is not None}
        k, table = tune_k(series, direction=rule.direction, events=EVENTS.get(rule.key, ()))
        print(f"\n{rule.key}: выбран k = {k}")
        for row in table:
            caught = f", событий поймано {len(row.events_caught)}" if rule.key in EVENTS else ""
            sample = ", ".join(d.isoformat() for d in row.alarms[:5])
            print(f"  k={row.k:<4} тревог в обычные дни: {len(row.alarms):3}{caught}  {sample}")


if __name__ == "__main__":
    main()
