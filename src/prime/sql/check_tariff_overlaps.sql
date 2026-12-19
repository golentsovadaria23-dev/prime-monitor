-- Проверка 5: пары строк цен одного тарифа, которые действуют одновременно
-- в отчётный день :day. valid_to входит в интервал (в справочнике это
-- последний день действия цены: 28.02, следующая цена с 01.03).
with active as (
    select tariff_id, monthly_fee, valid_from, valid_to,
           row_number() over (order by tariff_id, valid_from, valid_to, monthly_fee) as rn
    from {schema}.tariffs
    where valid_from <= :day
      and (valid_to is null or valid_to >= :day)
)
select a.tariff_id, a.monthly_fee as fee_a, b.monthly_fee as fee_b
from active a
join active b on b.tariff_id = a.tariff_id and b.rn > a.rn
order by 1, 2, 3
