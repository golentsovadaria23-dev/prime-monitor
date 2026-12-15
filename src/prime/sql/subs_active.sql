-- Активные подписки на момент :at (метрика 4).
-- Оформлена строго до :at и не отменена к :at. Отмена ровно в :at
-- относится к следующему периоду [at, ...), поэтому ended_at >= :at.
-- Из будущего берём только факт «к :at ещё не отменена».
select count(*) as active_subs
from {schema}.subscriptions
where started_at < :at
  and (ended_at is null or ended_at >= :at)
