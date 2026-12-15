-- ClickHouse-вариант sql/dash_paid_subs.sql: подписки с успешной оплатой в окне.
select uniqExact(subscription_id) as paid_subs
from {schema}.payments
where status = 'success'
  and paid_at >= {start:DateTime64(6, 'UTC')}
  and paid_at <  {end:DateTime64(6, 'UTC')}
