-- Проверки 1-3: число записей payments (все статусы) по суткам и часам UTC
-- за [start, end). Часы и дни без записей здесь не появляются: нулями их
-- дополняет checks.py по календарю.
select
    (paid_at at time zone 'UTC')::date                     as day,
    extract(hour from paid_at at time zone 'UTC')::integer as hour,
    count(*)                                               as n
from {schema}.payments
where paid_at >= :start
  and paid_at <  :end
group by 1, 2
