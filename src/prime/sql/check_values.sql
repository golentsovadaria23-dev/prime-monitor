-- Проверка 4: строки дня [start, end) с недопустимыми значениями и ключами.
-- Пустые ended_at, cancel_reason и канал клиента ошибкой не считаются.
with p as (
    select * from {schema}.payments where paid_at >= :start and paid_at < :end
),
s as (
    select * from {schema}.subscriptions
    where (started_at >= :start and started_at < :end)
       or (ended_at >= :start and ended_at < :end)
)
select
    (select count(*) from p where amount is null or amount <= 0)                 as bad_amount,
    (select count(*) from p where status is null
                               or status not in ('success', 'failed', 'refunded')) as bad_status,
    (select count(*) - count(distinct payment_id) from p)                        as duplicate_ids,
    (select count(*) from p where not exists (
        select 1 from {schema}.subscriptions x
        where x.subscription_id = p.subscription_id))                            as no_subscription,
    (select count(*) from s where ended_at < started_at)                         as bad_sub_dates,
    (select count(*) from s where owner_client_id is null)                       as no_owner
