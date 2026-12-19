-- Дашборд «Качество данных по источникам»: сколько строк дня проверено
-- правилом и сколько не прошло. Строки дня: платежи с paid_at в [start, end),
-- подписки с started_at в [start, end), клиенты с registered_at в [start, end).
with p as (
    select * from {schema}.payments where paid_at >= :start and paid_at < :end
),
s as (
    select * from {schema}.subscriptions where started_at >= :start and started_at < :end
),
c as (
    select * from {schema}.clients where registered_at >= :start and registered_at < :end
)
select 'payments' as "table", 'subscription_id' as field, 'not null' as rule,
       count(*) as checked, count(*) filter (where subscription_id is null) as failed from p
union all
select 'payments', 'amount', 'not null', count(*), count(*) filter (where amount is null) from p
union all
select 'payments', 'amount', '> 0', count(amount), count(*) filter (where amount <= 0) from p
union all
select 'payments', 'status', 'допустимое значение', count(*),
       count(*) filter (where status is null or status not in ('success', 'failed', 'refunded')) from p
union all
select 'payments', 'payment_method', 'допустимое значение', count(*),
       count(*) filter (where payment_method is null or payment_method not in ('card', 'sbp', 'wallet', 'balance')) from p
union all
select 'payments', 'subscription_id', 'есть подписка', count(*),
       count(*) filter (where not exists (
           select 1 from {schema}.subscriptions x where x.subscription_id = p.subscription_id)) from p
union all
select 'subscriptions', 'owner_client_id', 'not null', count(*), count(*) filter (where owner_client_id is null) from s
union all
select 'subscriptions', 'tariff_id', 'not null', count(*), count(*) filter (where tariff_id is null) from s
union all
select 'subscriptions', 'ended_at', '>= started_at', count(*) filter (where ended_at is not null),
       count(*) filter (where ended_at < started_at) from s
union all
select 'clients', 'acquisition_channel', 'not null', count(*),
       count(*) filter (where nullif(trim(acquisition_channel), '') is null) from c
