-- Факторы выручки для двух недель (факторный анализ).
-- Неделя base = [base_start, base_end), current = [cur_start, cur_end).
-- Выручка = Активные подписки x Платежей на подписку x Средний платёж.
-- Активные подписки недели = среднее число активных на конец каждых
-- из 7 суток (на моменты start + 1 день, ..., end).
with w(week, ws, we) as (
    values ('base',    cast(:base_start as timestamptz), cast(:base_end as timestamptz)),
           ('current', cast(:cur_start  as timestamptz), cast(:cur_end  as timestamptz))
),
pay as (
    select w.week,
           coalesce(sum(p.amount), 0) as revenue,
           count(p.payment_id)        as n_success
    from w
    left join {schema}.payments p
           on p.status  = 'success'
          and p.paid_at >= w.ws
          and p.paid_at <  w.we
    group by w.week
),
moments as (
    select w.week, gs as at
    from w
    cross join lateral generate_series(w.ws + interval '1 day', w.we, interval '1 day') gs
),
act as (
    select m.week, avg(cnt)::numeric as active_subs
    from moments m
    cross join lateral (
        select count(*) as cnt
        from {schema}.subscriptions s
        where s.started_at < m.at
          and (s.ended_at is null or s.ended_at >= m.at)
    ) c
    group by m.week
)
select pay.week, pay.revenue, pay.n_success, act.active_subs
from pay
join act using (week)
order by pay.week
