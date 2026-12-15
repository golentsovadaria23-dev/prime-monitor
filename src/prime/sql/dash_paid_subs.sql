-- Дашборд, карточка «Текущие с оплатой за 7 дней»: подписки с успешной
-- оплатой в [start, end).
select count(distinct subscription_id) as paid_subs
from {schema}.payments
where status  = 'success'
  and paid_at >= :start
  and paid_at <  :end
