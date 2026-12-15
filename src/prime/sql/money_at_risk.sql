-- Деньги под угрозой за [start, end) (метрика 7).
-- Подписка в зоне риска, если в окне у неё была неуспешная попытка списания,
-- а после первой такой попытки и до :end успешной оплаты не было.
-- Считаем по подпискам, а не по попыткам: повторные попытки одного
-- списания не умножают сумму. Сумма = максимальная сумма неуспешной попытки.
with f as (
    select subscription_id,
           min(paid_at) as first_failed_at,
           max(amount)  as amount
    from {schema}.payments
    where status = 'failed'
      and paid_at >= :start
      and paid_at <  :end
    group by subscription_id
)
select
    count(*)                    as n_failed_subs,
    count(*) filter (where not recovered)                    as n_at_risk,
    coalesce(sum(amount) filter (where not recovered), 0)    as amount_at_risk
from (
    select f.*,
           exists (
               select 1
               from {schema}.payments p
               where p.subscription_id = f.subscription_id
                 and p.status  = 'success'
                 and p.paid_at >  f.first_failed_at
                 and p.paid_at <  :end
           ) as recovered
    from f
) t
