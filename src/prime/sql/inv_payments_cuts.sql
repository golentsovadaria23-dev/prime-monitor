-- Расследование: платежи суток :days (массив дат) по статусу, способу оплаты,
-- тарифу и каналу владельца. Одна строка на день, разрез и его значение.
with names as (
    select distinct on (tariff_id) tariff_id, tariff_name
    from {schema}.tariffs
    order by tariff_id, valid_from desc
)
select d.day, v.cut, v.value,
       count(*)                                                   as n,
       count(*) filter (where p.status = 'success')               as n_success,
       count(*) filter (where p.status = 'failed')                as n_failed,
       coalesce(sum(p.amount) filter (where p.status = 'success'), 0) as revenue
from unnest(cast(:days as date[])) as d(day)
join {schema}.payments p
    on p.paid_at >= cast(d.day as timestamptz) and p.paid_at < cast(d.day + 1 as timestamptz)
left join {schema}.subscriptions s on s.subscription_id = p.subscription_id
left join {schema}.clients c on c.client_id = s.owner_client_id
left join names t on t.tariff_id = s.tariff_id
cross join lateral (values
    ('статус', coalesce(p.status, 'пусто')),
    ('способ оплаты', coalesce(p.payment_method, 'не указан')),
    ('тариф', coalesce(t.tariff_name, 'без тарифа')),
    ('канал', coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала'))
) as v(cut, value)
group by d.day, v.cut, v.value
