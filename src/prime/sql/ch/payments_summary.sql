-- ClickHouse-вариант sql/payments_summary.sql (метрики 1-3), то же определение.
select
    sumIf(amount, status = 'success')  as revenue,
    countIf(status = 'success')        as n_success,
    countIf(status = 'failed')         as n_failed
from {schema}.payments
where paid_at >= {start:DateTime64(6, 'UTC')}
  and paid_at <  {end:DateTime64(6, 'UTC')}
