"""Проверки качества данных (компонент 3.4).

Это проверки данных ПРАЙМ, а не тесты кода. Методология Даши:
docs/monitoring/data_quality.md.

Проверки 1-3 решают, можно ли доверять дню целиком (day_level=True).
Если хоть одна не прошла, pipeline не запускает бизнес-алёрты, сводка
показывает предупреждение о данных, а платёжные метрики, в окно которых
попал такой день, не публикуются (quality.py). Проверки 4-9 решают, можно
ли доверять конкретным цифрам: в CheckResult.metrics перечисляются метрики
под вопросом. Проверка 10 смотрит на сессии service_usage и даёт только
warning: по ним считается один разрез отмен, его и убирает quality.py.

Статусы (CheckResult.status): fail, pass, а также warning и skipped. Два
последних не проваливают проверку (passed=True): warning это странность,
при которой данным верим (в Telegram уходит короткая заметка), skipped это «проверить нечем».

Окно проверок: отчётный день [report_date - 1, report_date) в UTC.
Запросы считают агрегаты в базе ПРАЙМ (через prime.db и файлы в sql/),
сырые таблицы в Python не выгружаются. Пороги приходят в params из
раздела [checks] config.toml, там же записано, как они подобраны.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from prime.db import PrimeDB, fetch_all, fetch_one, utc_midnight
from prime.types import CheckResult

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "norm_weeks": 8,
    "min_points": 4,
    "empty_hours": 3,
    "tail_hours": 6,
    "tail_min_ratio": 0.5,
    "volume_tolerance": 0.5,
    "volume_warning": 0.3,
    "duplicate_window_minutes": 60,
    "duplicate_max_share": 0.01,
    "revenue_tolerance": 0.01,
    "usage_min_ratio": 0.5,
}

# На сколько дней назад ищем недостоверные дни: столько смотрит факторный
# анализ (две недели), остальным метрикам хватает меньшего.
LOOKBACK_DAYS = 14

PAYMENT_METRICS = ("revenue", "payments", "avg_payment", "failed_share")
# Метрика 7 считается по тем же платежам и по связи платежа с подпиской,
# поэтому наследует проверки статусов, сумм, дублей и связей (4, 8, 9).
RISK_METRICS = ("money_at_risk", "subs_at_risk", "recovered_3d_share", "failed_share_by_method")

NAMES = {
    1: "Данные за день есть",
    2: "День загружен целиком",
    3: "Объём платежей в норме",
    4: "Корректные значения",
    5: "Цены тарифов не пересекаются",
    6: "Нет массовых повторных списаний",
    7: "Выручка сходится с источником",
    8: "Нет дублей payment_id",
    9: "Связи между таблицами целы",
    10: "Сессии сервисов за день есть",
}

Hours = Mapping[date, list[int]]  # день -> 24 числа платежей по часам UTC


def _result(check_id: int, status: str, message: str = "", *, metrics: tuple[str, ...] = (),
            **details: Any) -> CheckResult:
    return CheckResult(
        check_id=check_id, name=NAMES[check_id], passed=status != "fail", day_level=check_id <= 3,
        message=message, details={"status": status, **details}, metrics=metrics,
    )


def _pct(x: float) -> str:
    return f"{x * 100:.1f}".replace(".", ",") + "%"


# ---------------------------------------------------------------- проверки дня (1-3), чистые функции


def check_dates_present(hours: Hours, day: date, params: dict) -> CheckResult:
    """1. За день есть хоть одна запись payments.

    День берём из календаря, а не из группировки: пустой день в ней не появится.
    """
    start = params.get("history_start")
    if start and day < start:
        return _result(1, "skipped", "день раньше начала истории")
    n = sum(hours.get(day, ()))
    if n == 0:
        return _result(1, "fail", "за день нет ни одного платежа", rows=0)
    return _result(1, "pass", rows=n)


def _same_weekday(hours: Hours, day: date, weeks: int) -> list[list[int]]:
    """Часовые профили того же дня недели за прошлые недели, пустые дни пропускаем."""
    past = (hours.get(day - timedelta(days=7 * i)) for i in range(1, weeks + 1))
    return [h for h in past if h and sum(h) > 0]


def check_day_complete(hours: Hours, day: date, params: dict) -> CheckResult:
    """2. День загружен целиком.

    Два признака обрыва: несколько обычно активных часов подряд без платежей
    и слишком маленькая доля последних часов суток. Второй нужен потому, что
    неполная выгрузка может не оборваться, а постепенно сойти на нет: 30.08.2026
    ни один час не пуст, но на последние 6 часов пришлось 6% платежей вместо 25%.
    """
    p = {**DEFAULTS, **params}
    today = hours.get(day)
    if not today or sum(today) == 0:
        return _result(2, "skipped", "за день нет платежей, см. проверку 1")
    past = _same_weekday(hours, day, int(p["norm_weeks"]))
    if len(past) < int(p["min_points"]):
        return _result(2, "skipped", "мало истории для сравнения", points=len(past))

    run = longest = longest_end = 0
    for h in range(24):
        active = median(x[h] for x in past) > 0
        run = run + 1 if active and today[h] == 0 else 0
        if run > longest:
            longest, longest_end = run, h
    if longest >= int(p["empty_hours"]):
        return _result(2, "fail", f"нет платежей с {longest_end - longest + 1:02d}:00 до {longest_end + 1:02d}:00 UTC",
                       empty_hours=longest)

    tail = int(p["tail_hours"])
    share = sum(today[-tail:]) / sum(today)
    usual = median(sum(x[-tail:]) / sum(x) for x in past)
    if usual and share < float(p["tail_min_ratio"]) * usual:
        return _result(
            2, "fail",
            f"платежи обрываются к концу суток: на последние {tail} ч пришлось {_pct(share)} "
            f"платежей, обычно {_pct(usual)}",
            tail_share=share, usual_tail_share=usual,
        )
    return _result(2, "pass", tail_share=share, usual_tail_share=usual)


def check_volume(hours: Hours, day: date, params: dict) -> CheckResult:
    """3. Число записей payments против медианы того же дня недели."""
    p = {**DEFAULTS, **params}
    n = sum(hours.get(day, ()))
    if n == 0:
        return _result(3, "skipped", "за день нет платежей, см. проверку 1")
    past = [sum(x) for x in _same_weekday(hours, day, int(p["norm_weeks"]))]
    if len(past) < int(p["min_points"]):
        return _result(3, "skipped", "мало истории для сравнения", points=len(past))
    norm = median(past)
    delta = n / norm - 1
    message = f"{n} записей при обычных {norm:.0f} ({delta * 100:+.0f}%)"
    status = "pass"
    if abs(delta) > float(p["volume_tolerance"]):
        status = "fail"
    elif abs(delta) > float(p["volume_warning"]):
        status = "warning"
    return _result(3, status, "" if status == "pass" else message, rows=n, norm=norm)


DAY_CHECKS = (check_dates_present, check_day_complete, check_volume)


def bad_days(hours: Hours, report_date: date, params: dict, *, lookback: int = LOOKBACK_DAYS) -> list[date]:
    """Недостоверные дни среди последних `lookback` суток перед датой отчёта.

    Считаем заново по источнику, а не по data/prime.db: ответ не зависит от
    того, какие дни уже обработаны, и отчёт за любую дату воспроизводим.
    """
    days = (report_date - timedelta(days=i) for i in range(lookback, 0, -1))
    return [d for d in days if any(not check(hours, d, params).passed for check in DAY_CHECKS)]


def load_hours(engine: Any, report_date: date, *, schema: str, params: dict) -> dict[date, list[int]]:
    """Часовые профили за все дни, которые нужны проверкам 1-3 и bad_days."""
    weeks = int(params.get("norm_weeks", DEFAULTS["norm_weeks"]))
    start = report_date - timedelta(days=LOOKBACK_DAYS + 7 * weeks)
    out = {start + timedelta(days=i): [0] * 24 for i in range((report_date - start).days)}
    window = {"start": utc_midnight(start), "end": utc_midnight(report_date)}
    for row in fetch_all(engine, "check_hourly", window, schema):
        out[row["day"]][row["hour"]] = row["n"]
    return out


# ---------------------------------------------------------------- проверки цифр (4-10)


def _day_window(report_date: date) -> dict[str, Any]:
    return {"start": utc_midnight(report_date - timedelta(days=1)), "end": utc_midnight(report_date)}


def _count_problems(check_id: int, row: Mapping[str, Any],
                    problems: Mapping[str, tuple[str, tuple[str, ...]]]) -> CheckResult:
    """Любое ненулевое число нарушений проваливает проверку.
    problems: столбец запроса -> (что не так, какие метрики под вопросом)."""
    found = {k: int(row[k]) for k in problems if row[k]}
    if not found:
        return _result(check_id, "pass")
    metrics = tuple(dict.fromkeys(m for k in found for m in problems[k][1]))
    return _result(check_id, "fail", "; ".join(f"{problems[k][0]}: {n}" for k, n in found.items()),
                   metrics=metrics, **found)


def check_values(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """4. Корректные значения: сумма > 0, известные статусы, отмена не раньше начала."""
    return _count_problems(4, fetch_one(engine, "check_values", _day_window(report_date), schema), {
        "bad_amount": ("сумма пустая или не больше нуля", ("revenue", "avg_payment", "money_at_risk")),
        "bad_status": ("неизвестный статус платежа", PAYMENT_METRICS + RISK_METRICS),
        "bad_sub_dates": ("подписка закончилась раньше начала", ("cancels", "active_subs", "churn_7d")),
    })


def check_tariff_intervals(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """5. В отчётный день у тарифа одна цена.

    Пересечение даёт warning, а не fail: наши метрики берут суммы из payments
    и к ценам по датам не присоединяются, поэтому выручка не двоится. Если
    появится метрика с таким соединением, проверку нужно сделать строгой.
    Пересечение длится месяцами, поэтому details["ongoing"] отмечает, что у тарифа
    оно было и накануне: сообщение уходит один раз, в первый день.
    """
    day = report_date - timedelta(days=1)
    rows = fetch_all(engine, "check_tariff_overlaps", {"day": day}, schema)
    if not rows:
        return _result(5, "pass")
    before = fetch_all(engine, "check_tariff_overlaps", {"day": day - timedelta(days=1)}, schema)
    ongoing = {r["tariff_id"] for r in rows} <= {r["tariff_id"] for r in before}
    text = "; ".join(f"тариф {r['tariff_id']}: {float(r['fee_a']):g} и {float(r['fee_b']):g} ₽" for r in rows)
    return _result(5, "warning", f"две цены в один день ({text}), на метрики не влияет",
                   overlaps=len(rows), ongoing=ongoing)


def check_duplicate_charges(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """6. Повторные списания: та же подписка, та же сумма, в пределах часа.

    Единичные повторы есть почти каждый день, поэтому проверяем их долю
    среди успешных платежей, а не само наличие.
    """
    p = {**DEFAULTS, **params}
    minutes = int(p["duplicate_window_minutes"])
    row = fetch_one(engine, "check_duplicate_charges", {**_day_window(report_date), "minutes": minutes}, schema)
    n, total = int(row["n_repeats"]), int(row["n_success"])
    share = n / total if total else 0.0
    details = {"repeats": n, "share": share, "amount": float(row["amount_repeats"])}
    if share > float(p["duplicate_max_share"]):
        return _result(6, "fail", f"{n} повторов в пределах {minutes} мин, {_pct(share)} успешных платежей",
                       metrics=("revenue", "payments", "avg_payment"), **details)
    return _result(6, "pass", **details)


def check_revenue_reconciles(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """7. Выручка, которую берут метрики, сходится с PostgreSQL до копейки.

    Метрики считают payments_summary в ClickHouse, если он настроен. Сверяем
    этот результат с прямой суммой в PostgreSQL и с суммой после соединения
    с подписками и клиентами (по ней считаются разрезы).
    """
    p = {**DEFAULTS, **params}
    window = _day_window(report_date)
    source = fetch_one(engine, "payments_summary", window, schema, source="pg")
    others = {"после соединения с клиентами": fetch_one(engine, "check_revenue_joined", window, schema)}
    if isinstance(engine, PrimeDB) and engine.ch is not None:
        others["в ClickHouse"] = fetch_one(engine, "payments_summary", window, schema, source="ch")

    base = Decimal(str(source["revenue"]))
    tolerance = Decimal(str(p["revenue_tolerance"]))
    problems = []
    for where, row in others.items():
        money = Decimal(str(row["revenue"])) - base
        count = int(row["n_success"]) - int(source["n_success"])
        if abs(money) > tolerance or count:
            problems.append(f"{where} {money:+.2f} ₽ и {count:+d} платежей")
    if problems:
        return _result(7, "fail", "расхождение с источником: " + "; ".join(problems),
                       metrics=("revenue", "payments", "avg_payment"), source_revenue=float(base))
    return _result(7, "pass", source_revenue=float(base))


def check_duplicate_ids(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """8. payment_id не повторяется. Это повторная загрузка одной и той же строки,
    а не повторное списание (проверка 6), поэтому порог нулевой."""
    return _count_problems(8, fetch_one(engine, "check_duplicate_ids", _day_window(report_date), schema), {
        "duplicate_ids": ("лишних строк с тем же payment_id", PAYMENT_METRICS + RISK_METRICS),
    })


def check_links(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """9. У платежа есть подписка, у подписки есть клиент: иначе строки
    пропадут из разрезов по каналам и тарифам."""
    return _count_problems(9, fetch_one(engine, "check_links", _day_window(report_date), schema), {
        "no_subscription": ("платежей без подписки", ("revenue", "payments", "money_at_risk", "subs_at_risk")),
        "no_owner": ("подписок без клиента", ("new_subs", "cancels")),
    })


def check_usage_present(engine: Any, report_date: date, *, schema: str, params: dict) -> CheckResult:
    """10. За день есть сессии service_usage, и их не аномально мало.

    Проверки 1-3 смотрят только на payments. По сессиям считается один разрез:
    отмены по минутам использования за 30 дней до отмены. Без сессий ушедшие
    клиенты выглядели бы не пользовавшимися сервисом. Остальным метрикам сессии
    не нужны, поэтому это warning: день достоверен, а разрез из
    details["blocked_dim"] quality.py заменяет на NULL.
    """
    p = {**DEFAULTS, **params}
    day = report_date - timedelta(days=1)
    start = p.get("history_start")
    if start and day < start:
        return _result(10, "skipped", "день раньше начала истории")
    weeks = int(p["norm_weeks"])
    window = {"start": utc_midnight(day - timedelta(days=7 * weeks)), "end": utc_midnight(report_date)}
    counts = {r["day"]: int(r["n"]) for r in fetch_all(engine, "check_usage", window, schema)}
    n = counts.get(day, 0)
    if n == 0:
        return _result(10, "warning", "за день нет ни одной сессии, отмены по использованию не публикуются",
                       rows=0, blocked_dim="usage")
    past = [c for i in range(1, weeks + 1) if (c := counts.get(day - timedelta(days=7 * i)))]
    if len(past) < int(p["min_points"]):
        return _result(10, "skipped", "мало истории для сравнения", rows=n, points=len(past))
    norm = median(past)
    if n < float(p["usage_min_ratio"]) * norm:
        return _result(10, "warning", f"{n} сессий при обычных {norm:.0f} ({(n / norm - 1) * 100:+.0f}%), "
                       "отмены по использованию не публикуются", rows=n, norm=norm, blocked_dim="usage")
    return _result(10, "pass", rows=n, norm=norm)


VALUE_CHECKS = (
    check_values, check_tariff_intervals, check_duplicate_charges,
    check_revenue_reconciles, check_duplicate_ids, check_links,
    check_usage_present,
)


# ---------------------------------------------------------------- точка входа этапа


def run_checks(engine: Any, report_date: date, *, schema: str, params: dict) -> list[CheckResult]:
    """Этап pipeline: выполнить проверки за дату отчёта.

    Возвращает по одному CheckResult на проверку. В details первой лежит
    bad_days: недостоверные дни за две недели, по ним quality.py решает, какие
    недельные цифры нельзя публиковать. Сбой подключения к базе не превращается
    в «проверка не прошла»: исключение уходит наверх, и день не отмечается
    обработанным.
    """
    day = report_date - timedelta(days=1)
    hours = load_hours(engine, report_date, schema=schema, params=params)
    results = [check(hours, day, params) for check in DAY_CHECKS]
    results[0].details["bad_days"] = [d.isoformat() for d in bad_days(hours, report_date, params)]
    results += [check(engine, report_date, schema=schema, params=params) for check in VALUE_CHECKS]
    for r in results:
        if r.status != "pass":
            log.info("Проверка %d (%s): %s. %s", r.check_id, r.name, r.status, r.message)
    return results
