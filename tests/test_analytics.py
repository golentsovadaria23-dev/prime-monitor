"""Тесты чистых функций метрик и факторного анализа (без базы)."""

from datetime import date
from decimal import Decimal

import pytest

from prime.analytics.factor import chain_substitution, factors_from_row, weeks
from prime.analytics.metrics import flow_metrics, payer_metrics, payment_metrics, ratio, windows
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


def test_payer_metrics_split_churn():
    rows = lambda *n: [{"payer": p, "n": x} for p, x in zip(("платящие", "пробные", "без оплаты"), n)]  # noqa: E731
    out = payer_metrics(rows(900, 50, 10), rows(1000, 40), rows(5), rows(100, 4, 1))
    v = {(m.name, m.window, m.dims["payer"]): m.value for m in out}
    assert v["churn_7d", "7d", "платящие"] == 0.1 and v["churn_7d", "7d", "пробные"] == 0.1
    assert v["churn_7d", "7d", "без оплаты"] is None  # на D-7 таких не было, делить не на что
    assert v["cancels", "day", "пробные"] == 0 and v["active_subs", "day", "платящие"] == 900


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


def test_dashboard_cancel_profile_sums_dims():
    from prime.analytics.dashboard import cancel_profile

    rows = [
        {"tariff": "Базовый", "lifetime": "до 30 дн.", "cancels": 2, "days_sum": 30, "revenue_sum": Decimal("400")},
        {"tariff": "Базовый", "lifetime": "от 90 дн.", "cancels": 1, "days_sum": 120, "revenue_sum": Decimal("1000")},
        {"tariff": "Расширенный", "lifetime": "от 90 дн.", "cancels": 1, "days_sum": 250, "revenue_sum": 2600},
    ]
    out = {(m.name, tuple(m.dims.items())): m.value for m in cancel_profile(rows, "day")}
    assert out[("cancels", (("tariff", "Базовый"),))] == 3
    assert out[("cancels", (("lifetime", "от 90 дн."),))] == 2
    assert out[("lifetime_days_avg", ())] == 100
    assert out[("lifetime_revenue_avg", ())] == 1000


def test_dashboard_revenue_splits_and_spend():
    from prime.analytics.dashboard import revenue_splits, spend

    rows = [
        {"channel": "crm", "stage": "first", "revenue": Decimal("100")},
        {"channel": "crm", "stage": "repeat", "revenue": Decimal("300")},
        {"channel": "social", "stage": "repeat", "revenue": Decimal("50")},
    ]
    out = {tuple(m.dims.items()): m.value for m in revenue_splits(rows, "7d")}
    assert out[(("channel", "crm"),)] == 400
    assert out[(("stage", "repeat"),)] == 350
    s = spend([{"channel": "crm", "spend": Decimal("10.5")}, {"channel": "social", "spend": 4}], "day")
    assert s[0].dims == {} and s[0].value == 14.5


class _FakeCH:
    def __init__(self):
        self.calls = []

    def query(self, sql, parameters):
        self.calls.append((sql, parameters))

        class R:
            def named_results(self_inner):
                return iter([{"revenue": Decimal("10"), "n_success": 1, "n_failed": 0}])

        return R()


def test_primedb_routes_to_clickhouse_when_variant_exists():
    from datetime import datetime, UTC

    from prime.db import PrimeDB, fetch_one, has_ch_variant

    ch = _FakeCH()
    db = PrimeDB(pg=None, ch=ch)
    assert has_ch_variant("payments_summary") and not has_ch_variant("subs_active")
    row = fetch_one(db, "payments_summary", {"start": datetime(2026, 8, 23, tzinfo=UTC), "end": datetime(2026, 8, 24, tzinfo=UTC)})
    assert row["n_success"] == 1
    sql, params = ch.calls[0]
    assert "prime.payments" in sql and "{start:DateTime64(6, 'UTC')}" in sql
    assert params == {"start": "2026-08-23 00:00:00.000000", "end": "2026-08-24 00:00:00.000000"}


def test_load_clickhouse_settings(monkeypatch):
    from prime.settings import _load_clickhouse

    monkeypatch.delenv("CH_HOST", raising=False)
    assert _load_clickhouse() is None
    monkeypatch.setenv("CH_HOST", "ch.example")
    monkeypatch.setenv("CH_PORT", "9440")
    monkeypatch.setenv("CH_SECURE", "true")
    ch = _load_clickhouse()
    assert ch.port == 9440 and ch.secure and "password" not in repr(ch)
