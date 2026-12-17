-- Успешные и неуспешные списания по способу оплаты за [start, end).
-- Метрика 7: доля отказов по способу оплаты.
select
    coalesce(payment_method, 'не указан')        as method,
    count(*) filter (where status = 'success')   as n_success,
    count(*) filter (where status = 'failed')    as n_failed
from {schema}.payments
where paid_at >= :start
  and paid_at <  :end
group by 1
order by 1
