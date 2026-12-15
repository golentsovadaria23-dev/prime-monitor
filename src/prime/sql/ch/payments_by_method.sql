-- ClickHouse-вариант sql/payments_by_method.sql (доля отказов по способу оплаты).
select
    if(payment_method = '' or payment_method is null, 'не указан', payment_method) as method,
    countIf(status = 'success') as n_success,
    countIf(status = 'failed')  as n_failed
from {schema}.payments
where paid_at >= {start:DateTime64(6, 'UTC')}
  and paid_at <  {end:DateTime64(6, 'UTC')}
group by method
order by method
