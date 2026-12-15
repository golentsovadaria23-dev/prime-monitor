-- Дашборд «Платежи по тарифам»: выручка и число успешных платежей
-- за [start, end) по тарифу подписки. Название тарифа берём по tariff_id:
-- у одного tariff_id несколько строк цен, но название одно.
with names as (
    select distinct on (tariff_id) tariff_id, tariff_name
    from {schema}.tariffs
    order by tariff_id, valid_from desc
)
select
    coalesce(n.tariff_name, 'без тарифа') as tariff,
    coalesce(sum(p.amount), 0)            as revenue,
    count(*)                              as payments
from {schema}.payments p
left join {schema}.subscriptions s on s.subscription_id = p.subscription_id
left join names n                  on n.tariff_id = s.tariff_id
where p.status  = 'success'
  and p.paid_at >= :start
  and p.paid_at <  :end
group by 1
order by 1
