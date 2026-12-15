-- Дашборд «Воронка привлечения»: клиенты, зарегистрированные в [start, end),
-- сколько из них к :end оформили любую подписку, пробную подписку и сколько
-- успешно заплатили. Всё, что после :end, не учитывается.
-- Пробная подписка не обязательный шаг (большинство оформляют сразу платную),
-- поэтому последовательная воронка: registered -> subscribed -> first_paid,
-- а funnel_trial показывается отдельно.
with reg as (
    select client_id
    from {schema}.clients
    where registered_at >= :start
      and registered_at <  :end
)
select
    count(*) as funnel_registered,
    count(*) filter (where exists (
        select 1 from {schema}.subscriptions s
        where s.owner_client_id = reg.client_id
          and s.started_at < :end
    )) as funnel_subscribed,
    count(*) filter (where exists (
        select 1 from {schema}.subscriptions s
        where s.owner_client_id = reg.client_id
          and s.is_trial
          and s.started_at < :end
    )) as funnel_trial,
    count(*) filter (where exists (
        select 1
        from {schema}.subscriptions s
        join {schema}.payments p on p.subscription_id = s.subscription_id
        where s.owner_client_id = reg.client_id
          and p.status  = 'success'
          and p.paid_at < :end
    )) as funnel_first_paid
from reg
