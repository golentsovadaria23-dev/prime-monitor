-- Расследование: оформления (kind = 'new_subs') и отмены (kind = 'cancels')
-- за сутки :days (массив дат) по каналу владельца, тарифу, партнёру,
-- пробному периоду и причине отмены.
with names as (
    select distinct on (tariff_id) tariff_id, tariff_name
    from {schema}.tariffs
    order by tariff_id, valid_from desc
),
events as (
    select d.day, 'new_subs' as kind, s.*
    from unnest(cast(:days as date[])) as d(day)
    join {schema}.subscriptions s
        on s.started_at >= cast(d.day as timestamptz) and s.started_at < cast(d.day + 1 as timestamptz)
    union all
    select d.day, 'cancels', s.*
    from unnest(cast(:days as date[])) as d(day)
    join {schema}.subscriptions s
        on s.ended_at >= cast(d.day as timestamptz) and s.ended_at < cast(d.day + 1 as timestamptz)
)
select e.kind, e.day, v.cut, v.value, count(*) as n
from events e
left join {schema}.clients c on c.client_id = e.owner_client_id
left join {schema}.partners p on p.partner_id = e.partner_id
left join names t on t.tariff_id = e.tariff_id
cross join lateral (values
    ('канал', coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала')),
    ('тариф', coalesce(t.tariff_name, 'без тарифа')),
    ('партнёр', coalesce(p.partner_name, 'без партнёра')),
    ('пробная', case when e.is_trial then 'да' else 'нет' end),
    ('причина отмены', case when e.kind = 'cancels' then coalesce(e.cancel_reason, 'не указана') end)
) as v(cut, value)
where v.value is not null
group by e.kind, e.day, v.cut, v.value
