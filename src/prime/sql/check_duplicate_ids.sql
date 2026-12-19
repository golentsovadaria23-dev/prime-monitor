-- Проверка 8: сколько лишних строк payments за [start, end) с уже
-- встретившимся за этот день payment_id (одна и та же строка загружена дважды).
select count(*) - count(distinct payment_id) as duplicate_ids
from {schema}.payments
where paid_at >= :start
  and paid_at <  :end
