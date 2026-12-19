-- Проверка 6: успешные списания дня [start, end), перед которыми у той же
-- подписки была успешная оплата на ту же сумму не раньше чем за :minutes минут.
with p as (
    select subscription_id, amount, paid_at, payment_id
    from {schema}.payments
    where status  = 'success'
      and paid_at >= :start - make_interval(mins => :minutes)
      and paid_at <  :end
),
g as (
    select paid_at, amount,
           lag(paid_at) over (partition by subscription_id, amount order by paid_at, payment_id) as prev_at
    from p
)
select
    count(*)                                                                        as n_success,
    count(*) filter (where paid_at - prev_at <= make_interval(mins => :minutes))    as n_repeats,
    coalesce(sum(amount) filter (
        where paid_at - prev_at <= make_interval(mins => :minutes)), 0)             as amount_repeats
from g
where paid_at >= :start
