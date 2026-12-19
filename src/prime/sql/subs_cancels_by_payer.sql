-- Отмены за [start, end) по тем же группам, что в subs_active_by_payer.sql.
-- Группа берётся на момент отмены: была ли успешная оплата до ended_at.
select payer, count(*) as n
from (
    select case when exists (
                    select 1 from {schema}.payments p
                    where p.subscription_id = s.subscription_id
                      and p.status  = 'success'
                      and p.paid_at < s.ended_at
                ) then 'платящие'
                when s.is_trial then 'пробные'
                else 'без оплаты' end as payer
    from {schema}.subscriptions s
    where s.ended_at >= :start
      and s.ended_at <  :end
) t
group by payer
