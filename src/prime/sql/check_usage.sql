-- Проверка 10: число сессий service_usage по суткам UTC за [start, end).
-- Суток без сессий здесь нет: нулями их дополняет checks.py по календарю.
select
    (started_at at time zone 'UTC')::date as day,
    count(*)                              as n
from {schema}.service_usage
where started_at >= :start
  and started_at <  :end
group by 1
