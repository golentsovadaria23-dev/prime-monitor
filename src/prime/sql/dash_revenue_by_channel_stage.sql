-- Дашборд, факторный анализ: выручка за [start, end) по каналу привлечения
-- владельца и по этапу. first: первая успешная оплата подписки за всю
-- историю (до этого платежа), repeat: последующие.
select
    coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала') as channel,
    case when exists (
        select 1 from {schema}.payments e
        where e.subscription_id = p.subscription_id
          and e.status  = 'success'
          and e.paid_at < p.paid_at
    ) then 'repeat' else 'first' end                               as stage,
    sum(p.amount)                                                  as revenue
from {schema}.payments p
left join {schema}.subscriptions s on s.subscription_id = p.subscription_id
left join {schema}.clients c       on c.client_id = s.owner_client_id
where p.status  = 'success'
  and p.paid_at >= :start
  and p.paid_at <  :end
group by 1, 2
order by 1, 2
