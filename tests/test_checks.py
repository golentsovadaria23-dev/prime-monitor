"""Тесты проверок качества данных (checks.py) и блокировки метрик (quality.py). Без базы."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from prime import checks, pipeline, quality, report, storage
from prime.types import CheckResult, DayResult, FactorResult, MetricValue

DAY = date(2026, 8, 30)
FLAT = [100] * 24


def history(**special) -> dict[date, list[int]]:
    """Ровные 10 недель до DAY включительно; special: {"2026-08-30": профиль}."""
    out = {DAY - timedelta(days=i): list(FLAT) for i in range(71)}
    out.update({date.fromisoformat(k): v for k, v in special.items()})
    return out


def test_normal_day_passes():
    assert [c(history(), DAY, {}).status for c in checks.DAY_CHECKS] == ["pass"] * 3


def test_empty_day_fails_only_first_check():
    """День без платежей: одно понятное предупреждение, а не три."""
    hours = history(**{"2026-08-30": [0] * 24})
    assert [c(hours, DAY, {}).status for c in checks.DAY_CHECKS] == ["fail", "skipped", "skipped"]


def test_day_before_history_is_skipped():
    r = checks.check_dates_present({}, date(2025, 1, 5), {"history_start": date(2025, 1, 6)})
    assert r.status == "skipped" and r.passed


def test_empty_hours_fail():
    r = checks.check_day_complete(history(**{"2026-08-30": [100] * 10 + [0] * 3 + [100] * 11}), DAY, {})
    assert r.status == "fail" and "с 10:00 до 13:00" in r.message
    ok = checks.check_day_complete(history(**{"2026-08-30": [100] * 10 + [0] * 2 + [100] * 12}), DAY, {})
    assert ok.passed


def test_fading_day_fails_without_empty_hours():
    """Так выглядит 30.08.2026: пустых часов нет, но к вечеру платежи сходят на нет."""
    profile = [240, 235, 220, 237, 211, 217, 165, 182, 146, 135, 137, 113,
               111, 107, 74, 69, 69, 71, 45, 42, 37, 24, 19, 6]
    r = checks.check_day_complete(history(**{"2026-08-30": profile}), DAY, {})
    assert r.status == "fail" and "обрываются" in r.message


@pytest.mark.parametrize("level, status", [(100, "pass"), (65, "warning"), (40, "fail"), (160, "fail")])
def test_volume(level, status):
    assert checks.check_volume(history(**{"2026-08-30": [level] * 24}), DAY, {}).status == status


def test_short_history_is_skipped():
    short = {d: h for d, h in history().items() if d > DAY - timedelta(days=22)}
    assert checks.check_volume(short, DAY, {}).status == "skipped"
    assert checks.check_day_complete(short, DAY, {}).status == "skipped"


def test_bad_days_looks_two_weeks_back():
    hours = history(**{"2026-08-17": [0] * 24, "2026-08-16": [0] * 24})
    assert checks.bad_days(hours, DAY + timedelta(days=1), {}) == [date(2026, 8, 17)]


# ---------------------------------------------------------------- проверки 4-9 на подставных ответах базы


def fake_db(monkeypatch, **rows):
    monkeypatch.setattr(checks, "fetch_all", lambda conn, name, *a, **k: rows[name])
    monkeypatch.setattr(checks, "fetch_one", lambda conn, name, *a, **k: rows[name])


CLEAN = dict.fromkeys(("bad_amount", "bad_status", "bad_sub_dates"), 0)


def test_values(monkeypatch):
    fake_db(monkeypatch, check_values=CLEAN)
    assert checks.check_values(None, DAY, schema="prime", params={}).status == "pass"
    fake_db(monkeypatch, check_values=CLEAN | {"bad_amount": 2})
    r = checks.check_values(None, DAY, schema="prime", params={})
    assert r.status == "fail" and r.metrics == ("revenue", "avg_payment", "money_at_risk")
    fake_db(monkeypatch, check_values=CLEAN | {"bad_status": 1})
    r = checks.check_values(None, DAY, schema="prime", params={})
    assert {"failed_share", "money_at_risk", "recovered_3d_share"} <= set(r.metrics)


def test_duplicate_ids_and_links(monkeypatch):
    fake_db(monkeypatch, check_duplicate_ids={"duplicate_ids": 0}, check_links={"no_subscription": 0, "no_owner": 0})
    assert checks.check_duplicate_ids(None, DAY, schema="prime", params={}).status == "pass"
    assert checks.check_links(None, DAY, schema="prime", params={}).status == "pass"
    fake_db(monkeypatch, check_duplicate_ids={"duplicate_ids": 1}, check_links={"no_subscription": 0, "no_owner": 3})
    r = checks.check_duplicate_ids(None, DAY, schema="prime", params={})
    assert (r.check_id, r.status) == (8, "fail") and {"revenue", "money_at_risk"} <= set(r.metrics)
    r = checks.check_links(None, DAY, schema="prime", params={})
    assert (r.check_id, r.status, r.metrics) == (9, "fail", ("new_subs", "cancels"))


def test_tariff_overlap_warns_but_does_not_fail(monkeypatch):
    fake_db(monkeypatch, check_tariff_overlaps=[{"tariff_id": 2, "fee_a": Decimal("449.00"), "fee_b": Decimal("429.00")}])
    r = checks.check_tariff_intervals(None, DAY, schema="prime", params={})
    assert r.passed and r.status == "warning" and "449" in r.message


def test_warning_sends_short_note_once(monkeypatch):
    """Пересечение цен началось 01.02: заметка в отчёте за 02.02, дальше тишина."""
    row = {"tariff_id": 2, "fee_a": Decimal(449), "fee_b": Decimal(429)}
    monkeypatch.setattr(checks, "fetch_all",
                        lambda conn, name, p, schema: [row] if p["day"] >= date(2026, 2, 1) else [])
    for report_date, count in ((date(2026, 2, 2), 2), (date(2026, 6, 10), 1)):
        check = checks.check_tariff_intervals(None, report_date, schema="prime", params={})
        r = DayResult(report_date=report_date, checks=[check])
        msgs = report.build_messages(r)
        assert r.day_trusted and len(msgs) == count
    volume = checks.check_volume(history(**{"2026-08-30": [65] * 24}), DAY, {})
    msgs = report.build_messages(DayResult(report_date=DAY + timedelta(days=1), checks=[volume]))
    assert msgs[1].startswith("ℹ️ Заметка о данных") and "-35%" in msgs[1]


@pytest.mark.parametrize("repeats, passed", [(15, True), (200, False)])
def test_duplicate_charges_compare_share(monkeypatch, repeats, passed):
    fake_db(monkeypatch, check_duplicate_charges={"n_success": 6000, "n_repeats": repeats, "amount_repeats": Decimal(1)})
    assert checks.check_duplicate_charges(None, DAY, schema="prime", params={}).passed is passed


@pytest.mark.parametrize("joined, passed", [("100.00", True), ("100.02", False)])
def test_revenue_reconciles(monkeypatch, joined, passed):
    fake_db(monkeypatch, payments_summary={"revenue": Decimal("100.00"), "n_success": 1},
            check_revenue_joined={"revenue": Decimal(joined), "n_success": 1})
    assert checks.check_revenue_reconciles(None, DAY, schema="prime", params={}).passed is passed


@pytest.mark.parametrize("today, weeks, status, blocked", [
    (15000, 8, "pass", None), (0, 8, "warning", "usage"), (7000, 8, "warning", "usage"),
    (0, 2, "warning", "usage"), (15000, 2, "skipped", None),
])
def test_usage_present(monkeypatch, today, weeks, status, blocked):
    rows = [{"day": DAY - timedelta(days=7 * i), "n": 15000} for i in range(1, weeks + 1)]
    fake_db(monkeypatch, check_usage=rows + ([{"day": DAY, "n": today}] if today else []))
    r = checks.check_usage_present(None, DAY + timedelta(days=1), schema="prime", params={})
    assert (r.check_id, r.status, r.passed, r.day_level) == (10, status, True, False)
    assert r.details.get("blocked_dim") == blocked


# ---------------------------------------------------------------- блокировка метрик


def test_missing_usage_blocks_only_usage_split():
    check = CheckResult(10, "сессии", True, False, "за день нет ни одной сессии",
                        details={"status": "warning", "blocked_dim": "usage"})
    r = DayResult(DAY, checks=[check], metrics=[
        MetricValue("cancels", "day", 10.0), MetricValue("cancels", "day", 10.0, {"channel": "crm"}),
        MetricValue("cancels", "day", 10.0, {"channel": "crm", "usage": "до 60 мин"}),
    ])
    quality.block_untrusted(r)
    assert [m.value for m in r.metrics] == [10, 10, None] and r.day_trusted
    assert "нет ни одной сессии" in report.build_data_note(r)



def day_result(report_date: date, bad: list[str], new_subs: float = 350) -> DayResult:
    return DayResult(
        report_date=report_date,
        checks=[CheckResult(1, "данные", report_date - timedelta(days=1) not in map(date.fromisoformat, bad),
                            True, details={"bad_days": bad})],
        metrics=[
            MetricValue("revenue", "day", 1.0), MetricValue("revenue", "7d", 7.0),
            MetricValue("revenue", "7d", 3.0, {"channel": "crm"}),
            MetricValue("new_subs", "day", new_subs), MetricValue("cancels", "7d", 9.0),
            MetricValue("recovered_3d_share", "7d", 0.5),
        ],
        factor=FactorResult(1, 1, []),
    )


def values(r: DayResult) -> dict:
    return {(m.name, m.window): m.value for m in r.metrics if not m.dims}


def test_bad_report_day_blocks_day_and_week():
    r = day_result(date(2026, 4, 15), ["2026-04-14"])
    quality.block_untrusted(r)
    v = values(r)
    assert v["revenue", "day"] is None and v["revenue", "7d"] is None and r.factor is None
    assert v["new_subs", "day"] == 350 and v["cancels", "7d"] == 9
    assert not any(m.dims for m in r.metrics)


@pytest.mark.parametrize("report_date, week, recovered, factor", [
    (date(2026, 4, 21), None, None, False),  # 14.04 ещё в неделе
    (date(2026, 4, 22), 7.0, None, False),   # неделя чистая, когорта и прошлая неделя нет
    (date(2026, 4, 25), 7.0, 0.5, False),
    (date(2026, 4, 29), 7.0, 0.5, True),
])
def test_past_bad_day_blocks_only_its_windows(report_date, week, recovered, factor):
    age = (report_date - date(2026, 4, 14)).days
    r = day_result(report_date, ["2026-04-14"] if age <= 14 else [])
    quality.block_untrusted(r)
    v = values(r)
    assert v["revenue", "day"] == 1 and v["revenue", "7d"] == week
    assert v["recovered_3d_share", "7d"] == recovered and (r.factor is not None) is factor


def test_missing_subscription_flow_is_blocked():
    r = day_result(date(2026, 8, 31), ["2026-08-30"], new_subs=0)
    quality.block_untrusted(r)
    assert values(r)["new_subs", "day"] is None


def test_summary_explains_gap_and_takes_channel_only():
    r = day_result(date(2026, 4, 17), ["2026-04-14", "2026-04-15"])
    r.metrics += [MetricValue("cancels", "day", 250.0),
                  MetricValue("cancels", "day", 240.0, {"lifetime": "от 90 дн."}),
                  MetricValue("cancels", "day", 90.0, {"channel": "crm"})]
    quality.block_untrusted(r)
    text = report.build_summary(r)
    assert "Неполные данные за 14.04, 15.04" in text
    assert "отмен: crm" in text and "от 90 дн." not in text


def test_history_skips_untrusted_days():
    conn = storage.connect(":memory:")
    for d, bad in ((date(2026, 4, 14), []), (date(2026, 4, 15), ["2026-04-14"])):
        storage.save_day(conn, day_result(d, bad), None)
    assert [d for d, _ in storage.metric_history(conn, "new_subs", date(2026, 4, 20), 28)] == [date(2026, 4, 14)]
    conn.close()


def test_pipeline_saves_null_for_bad_day(monkeypatch):
    src = day_result(date(2026, 4, 15), ["2026-04-14"])
    monkeypatch.setattr(pipeline, "_resolved", {
        "checks": lambda *a, **k: src.checks, "metrics": lambda *a, **k: src.metrics,
        "factor": lambda *a, **k: src.factor,
        # внешние источники не нужны: тест не должен ходить в сеть ЦБ и isdayoff
        "key_rate": lambda *a, **k: None, "day_type": lambda *a, **k: None,
        "rules": lambda *a, **k: pytest.fail("правила в недостоверный день не запускаются"),
    })
    conn = storage.connect(":memory:")
    pipeline.run_day(src.report_date, engine=None, store=conn, options=pipeline.RunOptions(send=False))
    rows = conn.execute("select value from metrics_daily where name = 'revenue'").fetchall()
    assert [r[0] for r in rows] == [None, None]
    conn.close()
