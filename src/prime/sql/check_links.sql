-- Проверка 9: строки дня [start, end) без обязательной связи. Внешних ключей
-- в учебной базе нет, а при соединении такие строки молча пропадают.
select
    (select count(*) from {schema}.payments p
     where p.paid_at >= :start and p.paid_at < :end
       and not exists (select 1 from {schema}.subscriptions s
                       where s.subscription_id = p.subscription_id)) as no_subscription,
    (select count(*) from {schema}.subscriptions s
     where ((s.started_at >= :start and s.started_at < :end)
         or (s.ended_at >= :start and s.ended_at < :end))
       and not exists (select 1 from {schema}.clients c
                       where c.client_id = s.owner_client_id))       as no_owner
