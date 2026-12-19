"""Метрики 1-7 за день и за 7 дней.

Отчёт за дату D описывает сутки D-1 (UTC). Окна полуоткрытые:
    day = [D-1, D),  7d = [D-7, D).
Все запросы видят данные строго до D, поэтому отчёт за прошлую дату
сегодня даёт то же число, что дал бы в тот день.

Числа считаются в базе (sql/*.sql). Здесь только деление и сборка
MetricValue. Деление вынесено в чистые функции, их можно проверить
без базы.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import Connection, Engine

from prime.db import fetch_all, fetch_one, to_float, utc_midnight
from prime.types import PAYERS, MetricValue, Window

NO_CHANNEL = "без канала"


def windows(report_date: date) -> dict[Window, tuple[date, date]]:
    """Границы окон [start, end) для даты отчёта."""
    return {
        "day": (report_date - timedelta(days=1), report_date),
        "7d": (report_date - timedelta(days=7), report_date),
    }


def ratio(num: Any, den: Any) -> float | None:
    """Деление, при нулевом знаменателе None (метрика не определена)."""
    n, d = to_float(num), to_float(den)
    if n is None or not d:
        return None
    return n / d


# --- чистые функции: строки из базы -> MetricValue -------------------------


def payment_metrics(row: dict[str, Any], window: Window) -> list[MetricValue]:
    """Метрики 1-3 из строки payments_summary.sql."""
    n_success, n_failed = row["n_success"], row["n_failed"]
    return [
        MetricValue("revenue", window, to_float(row["revenue"])),
        MetricValue("payments", window, float(n_success)),
        MetricValue("avg_payment", window, ratio(row["revenue"], n_success)),
        MetricValue("failed_share", window, ratio(n_failed, n_success + n_failed)),
    ]


def flow_metrics(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """Метрика 5 из строк subs_flow_by_channel.sql: итог и разрез по каналу."""
    out: list[MetricValue] = []
    total_new = sum(r["new_subs"] for r in rows)
    total_cancels = sum(r["cancels"] for r in rows)
    out += [
        MetricValue("new_subs", window, float(total_new)),
        MetricValue("cancels", window, float(total_cancels)),
        MetricValue("net_growth", window, float(total_new - total_cancels)),
    ]
    for r in rows:
        dims = {"channel": r["channel"] or NO_CHANNEL}
        out += [
            MetricValue("new_subs", window, float(r["new_subs"]), dims),
            MetricValue("cancels", window, float(r["cancels"]), dims),
            MetricValue("net_growth", window, float(r["new_subs"] - r["cancels"]), dims),
        ]
    return out


def method_metrics(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """Метрика 7: доля отказов по способу оплаты из payments_by_method.sql."""
    return [
        MetricValue(
            "failed_share_by_method",
            window,
            ratio(r["n_failed"], r["n_success"] + r["n_failed"]),
            {"method": r["method"]},
        )
        for r in rows
    ]


def payer_metrics(
    active: list[dict[str, Any]], active_start: list[dict[str, Any]],
    cancels_day: list[dict[str, Any]], cancels_7d: list[dict[str, Any]],
) -> list[MetricValue]:
    """Метрики 4-6 по группам PAYERS, разрез {"payer": ...}. Группа без строк это 0.

    Отток группы: её отмены за 7 дней / её активные на D-7. Группа отмены берётся
    на момент отмены: кто успел заплатить, уходит уже как платящий.
    """
    act, start, day, week = ({r["payer"]: float(r["n"]) for r in rows}
                             for rows in (active, active_start, cancels_day, cancels_7d))
    out: list[MetricValue] = []
    for p in PAYERS:
        dims = {"payer": p}
        out += [
            MetricValue("active_subs", "day", act.get(p, 0.0), dims),
            MetricValue("cancels", "day", day.get(p, 0.0), dims),
            MetricValue("cancels", "7d", week.get(p, 0.0), dims),
            MetricValue("churn_7d", "7d", ratio(week.get(p, 0.0), start.get(p)), dims),
        ]
    return out


# --- запросы к базе ---------------------------------------------------------


def compute_metrics(
    conn: Engine | Connection,
    report_date: date,
    *,
    schema: str = "prime",
    params: dict[str, Any] | None = None,
) -> list[MetricValue]:
    """Все метрики 1-7 для даты отчёта.

    params: раздел [metrics] из config.toml. Ключ recovery_days (по
    умолчанию 3): за сколько дней неуспешное списание считается восстановленным.
    """
    recovery_days = int((params or {}).get("recovery_days", 3))
    out: list[MetricValue] = []
    win = windows(report_date)

    for name, (start, end) in win.items():
        qp = {"start": utc_midnight(start), "end": utc_midnight(end)}
        out += payment_metrics(fetch_one(conn, "payments_summary", qp, schema), name)
        out += flow_metrics(fetch_all(conn, "subs_flow_by_channel", qp, schema), name)
        out += method_metrics(fetch_all(conn, "payments_by_method", qp, schema), name)

    # Метрика 4: активные на конец отчётного дня (момент D).
    active_end = fetch_one(conn, "subs_active", {"at": utc_midnight(report_date)}, schema)
    out.append(MetricValue("active_subs", "day", float(active_end["active_subs"])))

    # Метрика 6: отмены за 7 дней / активные на начало периода (момент D-7).
    start_7d, end_7d = win["7d"]
    active_start = fetch_one(conn, "subs_active", {"at": utc_midnight(start_7d)}, schema)
    cancels_7d = next(m.value for m in out if m.name == "cancels" and m.window == "7d" and not m.dims)
    out.append(MetricValue("active_subs_start", "7d", float(active_start["active_subs"])))
    out.append(MetricValue("churn_7d", "7d", ratio(cancels_7d, active_start["active_subs"])))

    # Те же метрики 4-6 отдельно для платящих и пробных.
    start_day, end_day = win["day"]
    out += payer_metrics(
        fetch_all(conn, "subs_active_by_payer", {"at": utc_midnight(report_date)}, schema),
        fetch_all(conn, "subs_active_by_payer", {"at": utc_midnight(start_7d)}, schema),
        fetch_all(conn, "subs_cancels_by_payer",
                  {"start": utc_midnight(start_day), "end": utc_midnight(end_day)}, schema),
        fetch_all(conn, "subs_cancels_by_payer",
                  {"start": utc_midnight(start_7d), "end": utc_midnight(end_7d)}, schema),
    )

    # Метрика 7: деньги под угрозой за 7 дней.
    params_7d = {"start": utc_midnight(start_7d), "end": utc_midnight(end_7d)}
    risk = fetch_one(conn, "money_at_risk", params_7d, schema)
    out += [
        MetricValue("money_at_risk", "7d", to_float(risk["amount_at_risk"])),
        MetricValue("subs_at_risk", "7d", float(risk["n_at_risk"])),
    ]

    # Доля восстановленных за recovery_days: когорта сдвинута назад, чтобы
    # окно восстановления каждой попытки закончилось до даты отчёта.
    cohort_end = report_date - timedelta(days=recovery_days)
    cohort_start = cohort_end - timedelta(days=7)
    rec = fetch_one(
        conn,
        "recovery_share",
        {
            "start": utc_midnight(cohort_start),
            "end": utc_midnight(cohort_end),
            "days": recovery_days,
        },
        schema,
    )
    out.append(
        MetricValue("recovered_3d_share", "7d", ratio(rec["n_recovered"], rec["n_failed_subs"]))
    )

    # Агрегаты дашборда (docs/dashboard.md). Отключаются dashboard = false в [metrics].
    if (params or {}).get("dashboard", True):
        from prime.analytics.dashboard import dashboard_metrics

        out += dashboard_metrics(conn, report_date, schema=schema, params=params)
    return out
