-- Новые подписки и отмены за [start, end) по каналу привлечения (метрика 5).
-- Канал берём у владельца подписки. Пустой канал и клиент без строки
-- в clients превращаются в 'без канала' до группировки.
with s as (
    select
        s.started_at,
        s.ended_at,
        coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала') as channel
    from {schema}.subscriptions s
    left join {schema}.clients c
           on c.client_id = s.owner_client_id
    where (s.started_at >= :start and s.started_at < :end)
       or (s.ended_at   >= :start and s.ended_at   < :end)
)
select
    channel,
    count(*) filter (where started_at >= :start and started_at < :end) as new_subs,
    count(*) filter (where ended_at   >= :start and ended_at   < :end) as cancels
from s
group by channel
order by channel
