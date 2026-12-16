-- Активные на конец окна подписки с успешной оплатой внутри окна [start, end).
-- Граница активности совпадает с subs_active.sql.
select count(*) as paid_subs
from {schema}.subscriptions s
where s.started_at < :end
  and (s.ended_at is null or s.ended_at >= :end)
  and exists (
      select 1
      from {schema}.payments p
      where p.subscription_id = s.subscription_id
        and p.status = 'success'
        and p.paid_at >= :start
        and p.paid_at < :end
  )
