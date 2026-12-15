-- Доля восстановленных за :days дней (метрика 7).
-- Когорта: подписки с первой неуспешной попыткой в [start, end).
-- Восстановлена, если успешная оплата пришла в течение :days дней после неё.
-- Вызывающий код ставит end = дата отчёта - days, чтобы окно восстановления
-- каждой попытки целиком лежало до даты отчёта (без информации из будущего).
with f as (
    select subscription_id, min(paid_at) as first_failed_at
    from {schema}.payments
    where status = 'failed'
      and paid_at >= :start
      and paid_at <  :end
    group by subscription_id
)
select
    count(*) as n_failed_subs,
    count(*) filter (where exists (
        select 1
        from {schema}.payments p
        where p.subscription_id = f.subscription_id
          and p.status  = 'success'
          and p.paid_at >  f.first_failed_at
          and p.paid_at <= f.first_failed_at + make_interval(days => :days)
    )) as n_recovered
from f
