-- Расследование: число строк по часам UTC за [start, end) в таблицах с событиями.
-- Подписки считаются дважды: оформления по started_at, отмены по ended_at.
-- Часы без строк здесь не появляются, нулями их дополняет investigator/facts.py.
select 'payments' as source, date_trunc('hour', paid_at) as hour, count(*) as n
from {schema}.payments where paid_at >= :start and paid_at < :end group by 2
union all
select 'new_subs', date_trunc('hour', started_at), count(*)
from {schema}.subscriptions where started_at >= :start and started_at < :end group by 2
union all
select 'cancels', date_trunc('hour', ended_at), count(*)
from {schema}.subscriptions where ended_at >= :start and ended_at < :end group by 2
union all
select 'transactions', date_trunc('hour', occurred_at), count(*)
from {schema}.transactions where occurred_at >= :start and occurred_at < :end group by 2
union all
select 'service_usage', date_trunc('hour', started_at), count(*)
from {schema}.service_usage where started_at >= :start and started_at < :end group by 2
union all
select 'support_tickets', date_trunc('hour', created_at), count(*)
from {schema}.support_tickets where created_at >= :start and created_at < :end group by 2
