"""Тесты правил аномалий и инцидентов (alerts/rules.py, alerts/incidents.py)."""

from datetime import date, timedelta
from functools import partial

from prime import storage
from prime.alerts import incidents, rules
from prime.types import Anomaly, CheckResult, DayResult, Incident, MetricValue

# Обычные отмены по дням недели (пн..вс) и обычные остальные метрики.
USUAL_CANCELS = [300, 280, 290, 310, 320, 260, 250]
CHANNELS = {"organic": 0.4, "partner_telecom": 0.35, "без канала": 0.25}


def day_metrics(report_date: date, cancels: float | None = None, top: str | None = None) -> list[MetricValue]:
    """Метрики за день: итог и разрез отмен по каналам, плюс выручка, доля неуспешных, новые."""
    wd = (report_date - timedelta(days=1)).weekday()
    wiggle = (report_date.toordinal() % 5) - 2  # небольшой шум, чтобы MAD не был нулём
    c = USUAL_CANCELS[wd] + wiggle * 6 if cancels is None else cancels
    rows = [
        MetricValue("cancels", "day", c),
        MetricValue("revenue", "day", 2_500_000 + wiggle * 20_000),
        MetricValue("failed_share", "day", 0.05 + wiggle * 0.002),
        MetricValue("new_subs", "day", 400 + wiggle * 8),
    ]
    if top:
        rows.append(MetricValue("cancels", "day", c - 120, {"channel": top}))
        rows.append(MetricValue("cancels", "day", 120, {"channel": "organic"}))
    else:
        for ch, share in CHANNELS.items():
            rows.append(MetricValue("cancels", "day", round(c * share), {"channel": ch}))
    return rows


def trusted_checks(ok: bool = True) -> list[CheckResult]:
    return [CheckResult(1, "даты на месте", ok, True)]


def fake_history(values: dict[date, float]):
    def history(name, before, days, window="day", dims=None):
        since = before - timedelta(days=days)
        return [(d, v) for d, v in sorted(values.items()) if since <= d < before]
    return history


# ---------------------------------------------------------------- норма


def test_mad_and_norm():
    assert rules.mad([1, 2, 3, 4, 100]) == 1
    norm = rules.make_norm([250, 240, 260, 255], k=3, direction="up", mad_floor_share=0)
    assert norm.median == 252.5
    assert norm.mad == 5
    assert norm.threshold == 267.5
    assert norm.is_anomalous(268) and not norm.is_anomalous(267)


def test_mad_floor_when_history_is_flat():
    norm = rules.make_norm([250, 250, 250, 250], k=3, direction="up", mad_floor_share=0.05)
    assert norm.mad == 12.5
    assert not norm.is_anomalous(260)


def test_not_enough_history():
    assert rules.make_norm([250, 260], k=3, direction="up", min_points=3) is None


def test_same_weekday_only():
    d = date(2026, 8, 24)
    values = {d - timedelta(days=i): float(i) for i in range(1, 40)}
    got = rules.same_weekday_values(fake_history(values), "cancels", d, weeks=4)
    assert got == [28.0, 21.0, 14.0, 7.0]


# ---------------------------------------------------------------- каналы и текст


def test_channel_phrases():
    f = partial(rules.describe_channel, almost_all=0.9, mostly=0.5)
    assert f({"partner_telecom": 95, "organic": 5}) == "почти все через partner_telecom"
    assert f({"partner_telecom": 90, "organic": 10}) == "почти все через partner_telecom"
    assert f({"partner_telecom": 60, "organic": 40}) == "в основном через partner_telecom"
    assert f({"a": 40, "b": 35, "c": 25}) == "распределены по каналам"
    assert f({"без канала": 95, "organic": 5}) == "почти все без канала"


def test_empty_channel_becomes_no_channel():
    rows = [MetricValue("cancels", "day", 5, {"channel": ""}), MetricValue("cancels", "day", 3, {"channel": "без канала"})]
    assert rules.channel_values(rows, "cancels") == {"без канала": 8}


def test_message_format():
    rule = rules.RULES[0]
    norm = rules.Norm(median=250, mad=10, k=3, direction="up", points=4)
    msg = rules.format_message(rule, 14_120, norm, date(2026, 8, 23), "почти все через partner_telecom")
    assert msg == "Отмены: 14 120 ⚠️ — обычно ~250 по воскресеньям (×56), почти все через partner_telecom"


# ---------------------------------------------------------------- evaluate


def build_history(until: date, days: int = 35) -> dict[date, float]:
    return {
        d: next(m.value for m in day_metrics(d) if m.name == "cancels" and not m.dims)
        for d in (until - timedelta(days=i) for i in range(1, days + 1))
    }


def test_cancels_spike_fires_with_channel():
    d = date(2026, 8, 24)  # данные за воскресенье 23.08
    result = DayResult(d, checks=trusted_checks(), metrics=day_metrics(d, cancels=14_120, top="partner_telecom"))
    found = rules.evaluate(result, history=fake_history(build_history(d)), params={"k": 3})
    keys = [a.key for a in found]
    assert "cancels_above_norm" in keys
    a = found[keys.index("cancels_above_norm")]
    assert "по воскресеньям" in a.message and "почти все через partner_telecom" in a.message


def test_usual_day_is_quiet():
    d = date(2026, 6, 10)
    # история по всем метрикам: значение берётся по имени метрики
    def history_fn(name, before, days, window="day", dims=None):
        out = []
        for i in range(1, days + 1):
            dd = before - timedelta(days=i)
            v = next(m.value for m in day_metrics(dd) if m.name == name and not m.dims)
            out.append((dd, v))
        return sorted(out)
    result = DayResult(d, checks=trusted_checks(), metrics=day_metrics(d))
    assert rules.evaluate(result, history=history_fn, params={"k": 3}) == []


def test_untrusted_day_runs_no_rules():
    d = date(2026, 8, 24)
    result = DayResult(d, checks=trusted_checks(ok=False), metrics=day_metrics(d, cancels=14_120))
    assert rules.evaluate(result, history=fake_history(build_history(d)), params={}) == []


def test_untrusted_metric_is_skipped():
    d = date(2026, 8, 24)
    checks = trusted_checks() + [CheckResult(4, "значения", False, False, metrics=("cancels",))]
    result = DayResult(d, checks=checks, metrics=day_metrics(d, cancels=14_120))
    found = rules.evaluate(result, history=fake_history(build_history(d)), params={})
    assert "cancels_above_norm" not in [a.key for a in found]


def test_disabled_and_k_by_rule():
    d = date(2026, 8, 24)
    result = DayResult(d, checks=trusted_checks(), metrics=day_metrics(d, cancels=14_120))
    hist = fake_history(build_history(d))
    assert not rules.evaluate(result, history=hist, params={"disabled": ["cancels_above_norm"]})
    assert not [a for a in rules.evaluate(result, history=hist, params={"k_by_rule": {"cancels_above_norm": 1e6}})
                if a.key == "cancels_above_norm"]


# ---------------------------------------------------------------- инциденты


def anomaly(key="cancels_above_norm"):
    return Anomaly(key=key, metric="cancels", value=14_120, norm=250, message="Отмены: 14 120 ⚠️")


def test_open_then_no_repeat_then_close():
    d1, d2, d3 = date(2026, 8, 23), date(2026, 8, 24), date(2026, 8, 25)
    up1 = incidents.update_incidents([], [anomaly()], d1, params={})
    assert [i.key for i in up1.opened] == ["cancels_above_norm"]

    open_now = [Incident("cancels_above_norm", "cancels", d1, id=1)]
    up2 = incidents.update_incidents(open_now, [anomaly()], d2, params={})
    assert up2.opened == [] and [i.key for i in up2.still_open] == ["cancels_above_norm"]

    up3 = incidents.update_incidents(open_now, [], d3, params={})
    assert up3.opened == [] and up3.closed[0].closed_on == d3 and up3.closed[0].status == "closed"


def test_untrusted_day_does_not_close():
    open_now = [Incident("cancels_above_norm", "cancels", date(2026, 8, 23), id=1)]
    up = incidents.update_incidents(open_now, [], date(2026, 8, 24), params={}, day_trusted=False)
    assert up.closed == [] and len(up.still_open) == 1


def test_unchecked_rule_does_not_close():
    """Правило не проверялось (метрика под вопросом): инцидент продолжается, проверенное закрывается."""
    d = date(2026, 8, 25)
    open_now = [Incident("cancels_above_norm", "cancels", date(2026, 8, 23), id=1),
                Incident("revenue_below_norm", "revenue", date(2026, 8, 23), id=2)]
    up = incidents.update_incidents(open_now, [], d, params={}, checked={"revenue_below_norm"})
    assert [i.key for i in up.still_open] == ["cancels_above_norm"]
    assert [i.key for i in up.closed] == ["revenue_below_norm"]


def test_evaluate_reports_checked_rules():
    d = date(2026, 8, 24)
    checks = trusted_checks() + [CheckResult(4, "значения", False, False, metrics=("cancels",))]
    result = DayResult(d, checks=checks, metrics=day_metrics(d))
    rules.evaluate(result, history=fake_history(build_history(d)), params={"disabled": ["new_subs_below_norm"]})
    assert result.rules_checked == {"failed_share_above_norm", "revenue_below_norm"}

    result = DayResult(d, checks=trusted_checks(ok=False), metrics=day_metrics(d))
    rules.evaluate(result, history=fake_history(build_history(d)), params={})
    assert result.rules_checked == frozenset()


def test_evaluate_reports_rules_without_history():
    d = date(2026, 8, 24)
    result = DayResult(d, checks=trusted_checks(), metrics=day_metrics(d))
    assert rules.evaluate(result, history=lambda *a, **kw: [], params={}) == []
    assert result.rules_checked == frozenset()
    assert result.rules_no_history == tuple(r.metric for r in rules.RULES)

    rules.evaluate(result, history=fake_history(build_history(d)), params={})
    assert result.rules_no_history == ()


def test_same_key_twice_in_one_day_is_one_incident():
    up = incidents.update_incidents([], [anomaly(), anomaly()], date(2026, 8, 23), params={})
    assert len(up.opened) == 1


# ---------------------------------------------------------------- сквозной прогон по хранилищу


def test_spike_on_two_days_gives_one_message(tmp_path):
    """22 и 23 августа отмены выше нормы: одно сообщение, на следующий день инцидент закрыт."""
    store = storage.connect(tmp_path / "prime.db")
    history = partial(storage.metric_history, store)
    spike = {date(2026, 8, 23): 9_800, date(2026, 8, 24): 14_120}  # отчёты за данные 22.08 и 23.08
    messages = []
    d = date(2026, 6, 1)
    while d <= date(2026, 8, 31):
        result = DayResult(d, checks=trusted_checks(), metrics=day_metrics(d, spike.get(d), "partner_telecom" if d in spike else None))
        result.anomalies = rules.evaluate(result, history=history, params={"k": 3})
        result.incidents = incidents.update_incidents(storage.open_incidents(store), result.anomalies, d, params={})
        messages += [(d, i.reason) for i in result.incidents.opened]
        storage.save_day(store, result, None)
        d += timedelta(days=1)

    assert [m[0] for m in messages] == [date(2026, 8, 23)]
    assert "почти все через partner_telecom" in messages[0][1]
    assert not [m for m in messages if m[0] == date(2026, 6, 11)]  # отчёт за 10.06 тихий
    row = store.execute("select opened_on, closed_on, status from incidents").fetchall()
    assert [tuple(r) for r in row] == [("2026-08-23", "2026-08-25", "closed")]


# ---------------------------------------------------------------- подбор k


def test_tune_k_picks_smallest_quiet_k():
    start = date(2026, 1, 1)
    series = {start + timedelta(days=i): USUAL_CANCELS[(start + timedelta(days=i - 1)).weekday()] + ((i * 7) % 11 - 5) * 4
              for i in range(200)}
    event = start + timedelta(days=180)
    series[event] = 5_000
    k, table = rules.tune_k(series, direction="up", events=[event])
    assert k is not None
    row = next(r for r in table if r.k == k)
    assert row.alarms == [] and row.events_caught == [event]
    assert all(r.alarms for r in table if r.k < k)
