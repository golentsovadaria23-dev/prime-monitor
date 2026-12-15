-- Дашборд «Отток по каналу и использованию»: отмены за [start, end)
-- по каналу владельца и минутам service_usage владельца за 30 дней до отмены.
with ended as (
    select s.subscription_id, s.owner_client_id, s.ended_at,
           coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала') as channel
    from {schema}.subscriptions s
    left join {schema}.clients c on c.client_id = s.owner_client_id
    where s.ended_at >= :start
      and s.ended_at <  :end
),
usage as (
    select e.subscription_id, e.channel,
           coalesce(sum(extract(epoch from least(u.ended_at, e.ended_at) - u.started_at) / 60.0), 0) as minutes
    from ended e
    left join {schema}.service_usage u
           on u.client_id  = e.owner_client_id
          and u.started_at >= e.ended_at - interval '30 days'
          and u.started_at <  e.ended_at
          and u.ended_at   >= u.started_at
    group by 1, 2
)
select
    channel,
    case when minutes < 60  then 'до 60 мин'
         when minutes < 300 then '60-300 мин'
         else 'от 300 мин' end as usage,
    count(*)                   as cancels
from usage
group by 1, 2
order by 1, 2
