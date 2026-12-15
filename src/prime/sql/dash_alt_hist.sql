-- Дашборд «Срок жизни подписки»: средний срок жизни (дни) всех подписок,
-- закончившихся до :end. База для сравнения с днём.
select avg(extract(epoch from ended_at - started_at) / 86400.0) as alt_days
from {schema}.subscriptions
where ended_at < :end
