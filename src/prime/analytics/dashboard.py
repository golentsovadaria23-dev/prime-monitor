"""Агрегаты для дашборда (договор: docs/dashboard.md).

Дашборд в ПРАЙМ не ходит: он читает data/prime.db. Эти агрегаты считаются
при утреннем запуске вместе с метриками 1-7 (их добавляет compute_metrics)
и пишутся в metrics_daily обычными MetricValue: имя, окно, разрез, значение.

Все запросы в sql/dash_*.sql, окна те же: day = [D-1, D), 7d = [D-7, D).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

from sqlalchemy import Connection, Engine

from prime.analytics.metrics import ratio, windows
from prime.db import fetch_all, fetch_one, to_float, utc_midnight
from prime.types import MetricValue, Window


# --- чистые функции: строки из базы -> MetricValue -------------------------


def tariff_payments(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """revenue и payments по {tariff} из dash_payments_by_tariff.sql."""
    out: list[MetricValue] = []
    for r in rows:
        dims = {"tariff": r["tariff"]}
        out.append(MetricValue("revenue", window, to_float(r["revenue"]), dims))
        out.append(MetricValue("payments", window, float(r["payments"]), dims))
    return out


def revenue_splits(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """revenue по {channel} и по {stage} из dash_revenue_by_channel_stage.sql."""
    by_channel: dict[str, float] = defaultdict(float)
    by_stage: dict[str, float] = defaultdict(float)
    for r in rows:
        v = to_float(r["revenue"]) or 0.0
        by_channel[r["channel"]] += v
        by_stage[r["stage"]] += v
    return [MetricValue("revenue", window, v, {"channel": k}) for k, v in sorted(by_channel.items())] + [
        MetricValue("revenue", window, v, {"stage": k}) for k, v in sorted(by_stage.items())
    ]


def cancel_profile(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """cancels по {tariff} и {lifetime}; для окна day ещё средние за жизнь.

    Строки dash_cancels_profile.sql сгруппированы по (tariff, lifetime),
    разрезы получаем суммированием.
    """
    by_tariff: dict[str, int] = defaultdict(int)
    by_life: dict[str, int] = defaultdict(int)
    n = 0
    days = revenue = 0.0
    for r in rows:
        by_tariff[r["tariff"]] += r["cancels"]
        by_life[r["lifetime"]] += r["cancels"]
        n += r["cancels"]
        days += to_float(r["days_sum"]) or 0.0
        revenue += to_float(r["revenue_sum"]) or 0.0
    out = [MetricValue("cancels", window, float(v), {"tariff": k}) for k, v in sorted(by_tariff.items())]
    out += [MetricValue("cancels", window, float(v), {"lifetime": k}) for k, v in sorted(by_life.items())]
    if window == "day":
        out.append(MetricValue("lifetime_days_avg", "day", ratio(days, n)))
        out.append(MetricValue("lifetime_revenue_avg", "day", ratio(revenue, n)))
    return out


def channel_usage(rows: list[dict[str, Any]]) -> list[MetricValue]:
    """cancels по {channel, usage} за день."""
    return [
        MetricValue("cancels", "day", float(r["cancels"]), {"channel": r["channel"], "usage": r["usage"]})
        for r in rows
    ]


def spend(rows: list[dict[str, Any]], window: Window) -> list[MetricValue]:
    """marketing_spend: итог и по {channel}."""
    total = sum((to_float(r["spend"]) or 0.0) for r in rows)
    return [MetricValue("marketing_spend", window, total)] + [
        MetricValue("marketing_spend", window, to_float(r["spend"]), {"channel": r["channel"]}) for r in rows
    ]


def dq(rows: list[dict[str, Any]]) -> list[MetricValue]:
    """dq_checked и dq_failed по {table, field, rule} за день."""
    out: list[MetricValue] = []
    for r in rows:
        dims = {"table": r["table"], "field": r["field"], "rule": r["rule"]}
        out.append(MetricValue("dq_checked", "day", float(r["checked"]), dims))
        out.append(MetricValue("dq_failed", "day", float(r["failed"]), dims))
    return out


# --- запросы к базе ---------------------------------------------------------


def dashboard_metrics(
    conn: Engine | Connection,
    report_date: date,
    *,
    schema: str = "prime",
    params: dict[str, Any] | None = None,
) -> list[MetricValue]:
    """Все дополнительные агрегаты дашборда для даты отчёта."""
    out: list[MetricValue] = []
    win = windows(report_date)
    p = {name: {"start": utc_midnight(s), "end": utc_midnight(e)} for name, (s, e) in win.items()}

    for name in ("day", "7d"):
        out += tariff_payments(fetch_all(conn, "dash_payments_by_tariff", p[name], schema), name)
        out += cancel_profile(fetch_all(conn, "dash_cancels_profile", p[name], schema), name)
        out += spend(fetch_all(conn, "dash_marketing_spend", p[name], schema), name)

    out += revenue_splits(fetch_all(conn, "dash_revenue_by_channel_stage", p["7d"], schema), "7d")
    out += channel_usage(fetch_all(conn, "dash_cancels_by_channel_usage", p["day"], schema))

    funnel = fetch_one(conn, "dash_funnel", p["7d"], schema)
    out += [MetricValue(k, "7d", float(funnel[k])) for k in ("funnel_registered", "funnel_subscribed", "funnel_trial", "funnel_first_paid")]

    paid = fetch_one(conn, "dash_paid_subs", p["7d"], schema)
    out.append(MetricValue("paid_subs_7d", "7d", float(paid["paid_subs"])))

    alt = fetch_one(conn, "dash_alt_hist", p["day"], schema)
    out.append(MetricValue("alt_days_hist", "day", to_float(alt["alt_days"])))

    out += dq(fetch_all(conn, "dash_dq", p["day"], schema))
    return out
