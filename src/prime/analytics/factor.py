"""Факторный анализ выручки «7 дней против предыдущих 7».

Выручка = Активные подписки x Платежей на подписку x Средний платёж
        =        A         x      P / A           x      R / P

Отчёт за 24.08: текущая неделя 17-23.08, предыдущая 10-16.08.
Изменение выручки раскладываем цепными подстановками в порядке
A -> платежей на подписку -> средний платёж:

    dA = (A1 - A0) * k0 * c0
    dk = A1 * (k1 - k0) * c0
    dc = A1 * k1 * (c1 - c0)

dA + dk + dc = R1 - R0 точно, остатка нет. Результат идёт в каскадную
диаграмму (report.py): base, три шага, current.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import Connection, Engine

from prime.db import fetch_all, to_float, utc_midnight
from prime.types import FactorResult, FactorStep

FACTORS = ("active_subs", "payments_per_sub", "avg_payment")


def factors_from_row(row: dict[str, Any]) -> dict[str, float]:
    """Факторы недели из строки factor_inputs.sql."""
    active = to_float(row["active_subs"]) or 0.0
    n = float(row["n_success"])
    revenue = to_float(row["revenue"]) or 0.0
    return {
        "revenue": revenue,
        "active_subs": active,
        "payments_per_sub": n / active if active else 0.0,
        "avg_payment": revenue / n if n else 0.0,
    }


def chain_substitution(base: dict[str, float], current: dict[str, float]) -> FactorResult:
    """Вклады факторов в изменение выручки, чистая функция без базы.

    base и current: словари с ключами active_subs, payments_per_sub,
    avg_payment (и, по желанию, revenue). Выручка пересчитывается из
    факторов, поэтому base + сумма вкладов = current сходится точно.
    """
    a0, k0, c0 = (base[f] for f in FACTORS)
    a1, k1, c1 = (current[f] for f in FACTORS)
    steps = [
        FactorStep("active_subs", (a1 - a0) * k0 * c0),
        FactorStep("payments_per_sub", a1 * (k1 - k0) * c0),
        FactorStep("avg_payment", a1 * k1 * (c1 - c0)),
    ]
    return FactorResult(
        base=a0 * k0 * c0,
        current=a1 * k1 * c1,
        steps=steps,
        factors_base={f: base[f] for f in FACTORS},
        factors_current={f: current[f] for f in FACTORS},
    )


def weeks(report_date: date) -> dict[str, tuple[date, date]]:
    """Границы недель [start, end): текущая и предыдущая."""
    cur_start = report_date - timedelta(days=7)
    base_start = report_date - timedelta(days=14)
    return {"base": (base_start, cur_start), "current": (cur_start, report_date)}


def factor_analysis(
    conn: Engine | Connection,
    report_date: date,
    *,
    schema: str = "prime",
    params: dict[str, Any] | None = None,
) -> FactorResult:
    """Факторный анализ для даты отчёта: запрос к базе + цепные подстановки."""
    w = weeks(report_date)
    params = {
        "base_start": utc_midnight(w["base"][0]),
        "base_end": utc_midnight(w["base"][1]),
        "cur_start": utc_midnight(w["current"][0]),
        "cur_end": utc_midnight(w["current"][1]),
    }
    rows = {r["week"]: r for r in fetch_all(conn, "factor_inputs", params, schema)}
    return chain_substitution(factors_from_row(rows["base"]), factors_from_row(rows["current"]))
