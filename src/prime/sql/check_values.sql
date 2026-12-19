-- Проверка 4: строки дня [start, end) с недопустимыми значениями.
-- Пустые ended_at, cancel_reason и канал клиента ошибкой не считаются.
select
    (select count(*) from {schema}.payments
     where paid_at >= :start and paid_at < :end
       and (amount is null or amount <= 0))                                     as bad_amount,
    (select count(*) from {schema}.payments
     where paid_at >= :start and paid_at < :end
       and (status is null or status not in ('success', 'failed', 'refunded'))) as bad_status,
    (select count(*) from {schema}.subscriptions
     where ended_at >= :start and ended_at < :end
       and ended_at < started_at)                                               as bad_sub_dates
