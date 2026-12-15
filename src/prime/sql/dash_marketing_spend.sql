-- Дашборд, CAC: расход на привлечение по каналу за даты [start, end).
-- spend_date это дата без времени, сравниваем с датами.
select
    coalesce(nullif(trim(channel), ''), 'без канала') as channel,
    sum(amount)                                       as spend
from {schema}.marketing_spend
where spend_date >= cast(:start as date)
  and spend_date <  cast(:end as date)
group by 1
order by 1
