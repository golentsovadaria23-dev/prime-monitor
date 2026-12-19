"""Что делать с метриками, если в их окно попал недостоверный день.

Такие цифры записываются как NULL, а не как ноль или заниженная сумма:
неделя с пустым днём иначе выглядит падением выручки. Причина остаётся в
check_results (details.bad_days первой проверки) и в сводке.

Блокируются только метрики, которые считаются по платежам. Подписки и
отмены приходят из другой таблицы: 14-15.04.2026 платежей нет, а подписки
есть. Если же в недостоверный день нет и ни одной новой подписки, поток
подписок тоже не подтверждён, и дневные new_subs, cancels, net_growth
не публикуются.

Отдельно проверка 10: если за день нет сессий service_usage, в NULL уходит
разрез отмен по использованию. Его строки остаются, чтобы дашборд отличал
«не публикуем» от «не считали». Итог отмен и другие разрезы не меняются.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

from prime.types import CheckResult, DayResult, MetricValue

PAYMENT_METRICS = frozenset({
    "revenue", "payments", "avg_payment", "failed_share", "failed_share_by_method",
    "money_at_risk", "subs_at_risk", "paid_subs_7d", "funnel_first_paid",
})
FLOW_METRICS = frozenset({"new_subs", "cancels", "net_growth"})


def bad_days(checks: list[CheckResult]) -> list[date]:
    """Недостоверные дни за две недели, которые нашли проверки."""
    for c in checks:
        if "bad_days" in c.details:
            return [date.fromisoformat(d) for d in c.details["bad_days"]]
    return []


def block_dims(result: DayResult) -> None:
    """NULL в разрезах, для которых проверка не нашла исходных данных (details["blocked_dim"])."""
    dims = {c.details["blocked_dim"] for c in result.checks if c.details.get("blocked_dim")}
    if dims:
        result.metrics = [replace(m, value=None) if dims & set(m.dims) else m for m in result.metrics]


def block_untrusted(result: DayResult, *, recovery_days: int = 3) -> None:
    """Убрать из result цифры, в окно которых попал недостоверный день."""
    block_dims(result)
    bad = bad_days(result.checks)
    if not bad:
        return

    def hit(days: int) -> bool:
        return any(d >= result.report_date - timedelta(days=days) for d in bad)

    new_subs = next((m.value for m in result.metrics
                     if m.name == "new_subs" and m.window == "day" and not m.dims), None)
    no_flow = hit(1) and not new_subs

    def blocked(m: MetricValue) -> bool:
        if m.name == "recovered_3d_share":  # когорта сдвинута назад на recovery_days
            return hit(7 + recovery_days)
        if m.name in PAYMENT_METRICS:
            return hit(1 if m.window == "day" else 7)
        return no_flow and m.name in FLOW_METRICS and m.window == "day"

    # Итог остаётся строкой с NULL, разрезы убираем: их сумма по пустым
    # значениям на дашборде превратилась бы в ноль.
    result.metrics = [
        replace(m, value=None) if blocked(m) else m
        for m in result.metrics if not (m.dims and blocked(m))
    ]
    if hit(14):
        result.factor = None
