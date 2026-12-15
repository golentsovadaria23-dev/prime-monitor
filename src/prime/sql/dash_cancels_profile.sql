-- Дашборд: отмены за [start, end) по тарифу и сроку жизни подписки,
-- плюс суммы для среднего срока жизни и средней выручки за жизнь.
-- Выручка за жизнь: успешные платежи подписки до :end.
with names as (
    select distinct on (tariff_id) tariff_id, tariff_name
    from {schema}.tariffs
    order by tariff_id, valid_from desc
),
ended as (
    select s.subscription_id,
           coalesce(n.tariff_name, 'без тарифа')                      as tariff,
           extract(epoch from s.ended_at - s.started_at) / 86400.0     as days
    from {schema}.subscriptions s
    left join names n on n.tariff_id = s.tariff_id
    where s.ended_at >= :start
      and s.ended_at <  :end
)
select
    e.tariff,
    case when e.days < 30 then 'до 30 дн.'
         when e.days < 90 then '30-90 дн.'
         else 'от 90 дн.' end                       as lifetime,
    count(*)                                        as cancels,
    sum(e.days)                                     as days_sum,
    coalesce(sum(r.revenue), 0)                     as revenue_sum
from ended e
left join lateral (
    select sum(p.amount) as revenue
    from {schema}.payments p
    where p.subscription_id = e.subscription_id
      and p.status  = 'success'
      and p.paid_at < :end
) r on true
group by 1, 2
order by 1, 2
