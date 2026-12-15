-- Платежи за период [start, end): выручка, число успешных и неуспешных.
-- Метрики 1-3. Выручка = только status = 'success'.
-- Попытка списания = success или failed; refunded это возврат,
-- а не попытка, в знаменатель доли неуспешных не входит.
select
    coalesce(sum(amount) filter (where status = 'success'), 0) as revenue,
    count(*) filter (where status = 'success')                 as n_success,
    count(*) filter (where status = 'failed')                  as n_failed
from {schema}.payments
where paid_at >= :start
  and paid_at <  :end
