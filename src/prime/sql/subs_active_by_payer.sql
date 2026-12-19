-- Активные подписки на момент at по группам: платящие, пробные, без оплаты.
-- Граница активности совпадает с subs_active.sql, группы в сумме дают его итог.
-- Флаг is_trial после первой оплаты в базе не сбрасывается, поэтому платящую
-- подписку определяет успешная оплата до этого момента, а не флаг. Пробная: is_trial и оплат ещё не было.
select payer, count(*) as n
from (
    select case when exists (
                    select 1 from {schema}.payments p
                    where p.subscription_id = s.subscription_id
                      and p.status  = 'success'
                      and p.paid_at < :at
                ) then 'платящие'
                when s.is_trial then 'пробные'
                else 'без оплаты' end as payer
    from {schema}.subscriptions s
    where s.started_at < :at
      and (s.ended_at is null or s.ended_at >= :at)
) t
group by payer
