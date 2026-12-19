-- Проверка 7: выручка и число успешных платежей [start, end) после соединения
-- с подписками и клиентами, как в разрезах по каналам. Если соединение теряет
-- или размножает строки, итог разойдётся с payments_summary.sql.
select
    coalesce(sum(p.amount), 0) as revenue,
    count(*)                   as n_success
from {schema}.payments p
join {schema}.subscriptions s on s.subscription_id = p.subscription_id
join {schema}.clients c       on c.client_id = s.owner_client_id
where p.status  = 'success'
  and p.paid_at >= :start
  and p.paid_at <  :end
