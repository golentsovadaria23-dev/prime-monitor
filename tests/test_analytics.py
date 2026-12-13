"""Тесты чистых функций метрик и факторного анализа (без базы)."""

from datetime import date
from decimal import Decimal

import pytest

from prime.analytics.factor import chain_substitution, factors_from_row, weeks
from prime.analytics.metrics import flow_metrics, payment_metrics, ratio, windows
from prime.db import load_sql


def test_windows_half_open():
    w = windows(date(2026, 8, 24))
    assert w["day"] == (date(2026, 8, 23), date(2026, 8, 24))
    assert w["7d"] == (date(2026, 8, 17), date(2026, 8, 24))


def test_weeks_for_24_august():
    w = weeks(date(2026, 8, 24))
    assert w["current"] == (date(2026, 8, 17), date(2026, 8, 24))  # 17-23.08
    assert w["base"] == (date(2026, 8, 10), date(2026, 8, 17))  # 10-16.08


def test_ratio_zero_denominator():
    assert ratio(5, 0) is None
    assert ratio(Decimal("1"), 4) == 0.25


def test_payment_metrics():
    row = {"revenue": Decimal("1000.00"), "n_success": 4, "n_failed": 1}
    m = {x.name: x.value for x in payment_metrics(row, "day")}
    assert m == {"revenue": 1000.0, "payments": 4.0, "avg_payment": 250.0, "failed_share": 0.2}


def test_flow_metrics_totals_and_channels():
    rows = [
        {"channel": "partner_telecom", "new_subs": 3, "cancels": 10},
        {"channel": "без канала", "new_subs": 2, "cancels": 0},
    ]
    out = flow_metrics(rows, "day")
    total = {x.name: x.value for x in out if not x.dims}
    assert total == {"new_subs": 5.0, "cancels": 10.0, "net_growth": -5.0}
    tel = {x.name: x.value for x in out if x.dims.get("channel") == "partner_telecom"}
    assert tel["net_growth"] == -7.0


def test_chain_substitution_sums_exactly():
    base = factors_from_row({"revenue": Decimal("275000"), "n_success": 1000, "active_subs": Decimal("30000")})
    cur = factors_from_row({"revenue": Decimal("341250"), "n_success": 1050, "active_subs": Decimal("30500")})
    r = chain_substitution(base, cur)
    assert r.base == pytest.approx(275000)
    assert r.current == pytest.approx(341250)
    assert r.base + sum(s.contribution for s in r.steps) == pytest.approx(r.current)
    # рост цены 275 -> 325 даёт основной вклад
    by = {s.factor: s.contribution for s in r.steps}
    assert by["avg_payment"] > by["active_subs"] + by["payments_per_sub"]


def test_only_price_changed():
    base = {"active_subs": 100.0, "payments_per_sub": 0.25, "avg_payment": 275.0}
    cur = {"active_subs": 100.0, "payments_per_sub": 0.25, "avg_payment": 325.0}
    by = {s.factor: s.contribution for s in chain_substitution(base, cur).steps}
    assert by == {"active_subs": 0.0, "payments_per_sub": 0.0, "avg_payment": 1250.0}


def test_load_sql_schema_and_params():
    q = load_sql("payments_summary", "prime")
    assert "prime.payments" in q and ":start" in q and ":end" in q
    with pytest.raises(ValueError):
        load_sql("payments_summary", "prime; drop table x")
