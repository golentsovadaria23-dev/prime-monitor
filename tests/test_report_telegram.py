"""Тесты сводки (report.py) и отправки в Telegram (notify/telegram.py).

В Telegram ничего не уходит: запросы перехватывает httpx.MockTransport.
"""

from datetime import date

import httpx
import pytest

from prime import report as rep
from prime.notify import telegram
from prime.types import (
    Anomaly,
    CheckResult,
    DayContext,
    DayResult,
    FactorResult,
    FactorStep,
    Incident,
    IncidentUpdate,
    KeyRate,
    MetricValue,
    Report,
)

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmn"


def day(**overrides) -> DayResult:
    """Отчёт за 24.08.2026 (данные за воскресенье 23.08) с отменами выше нормы."""
    anomaly = Anomaly(
        key="cancels_above_norm", metric="cancels", value=14120, norm=250,
        message="Отмены: 14 120 ⚠️ обычно ~250 по воскресеньям (×56), почти все через partner_telecom",
    )
    base = dict(
        report_date=date(2026, 8, 24),
        context=DayContext(key_rate=KeyRate(16.0, date(2026, 7, 25)), day_type="выходной"),
        checks=[CheckResult(i, f"проверка {i}", True, i <= 3) for i in range(1, 8)],
        metrics=[
            MetricValue("revenue", "day", 1_234_567.0),
            MetricValue("revenue", "7d", 8_640_000.0),
            MetricValue("payments", "day", 3456),
            MetricValue("avg_payment", "day", 357.2),
            MetricValue("failed_share", "day", 0.042),
            MetricValue("active_subs", "day", 120_345),
            MetricValue("new_subs", "day", 1200),
            MetricValue("cancels", "day", 14120),
            MetricValue("cancels", "day", 14000, {"channel": "partner_telecom"}),
            MetricValue("cancels", "day", 120, {"channel": "без канала"}),
            MetricValue("churn_7d", "7d", 0.018),
            MetricValue("money_at_risk", "7d", 45_000),
            MetricValue("recovered_3d_share", "7d", 0.62),
            MetricValue("failed_share_by_method", "7d", 0.061, {"method": "card"}),
        ],
        factor=FactorResult(
            base=8_520_000, current=8_640_000,
            steps=[FactorStep("active_subs", 80_000), FactorStep("payments_per_sub", -10_000),
                   FactorStep("avg_payment", 50_000)],
        ),
        anomalies=[anomaly],
        incidents=IncidentUpdate(opened=[Incident("cancels_above_norm", "cancels", date(2026, 8, 24),
                                                  reason=anomaly.message)]),
    )
    base.update(overrides)
    return DayResult(**base)


# ---------------------------------------------------------------- сводка


def test_summary_splits_churn_by_payer():
    r = day()
    r.metrics += [MetricValue("active_subs", "day", 118_000, {"payer": "платящие"}),
                  MetricValue("active_subs", "day", 1_900, {"payer": "пробные"}),
                  MetricValue("cancels", "7d", 1_743, {"payer": "платящие"}),
                  MetricValue("churn_7d", "7d", 0.009, {"payer": "платящие"}),
                  MetricValue("cancels", "7d", 26, {"payer": "пробные"}),
                  MetricValue("churn_7d", "7d", 0.013, {"payer": "пробные"})]
    text = rep.build_summary(r).replace("\xa0", " ")
    assert "платящие 118 000 · пробные 1 900" in text
    assert "платящие 0,9% (1 743) · пробные 1,3% (26)" in text


def test_summary_says_rules_not_checked_without_history():
    text = rep.build_summary(day(anomalies=[], rules_no_history=("cancels", "revenue")))
    assert "Правила алёртов не проверены, мало истории: отмены, выручка" in text
    assert "не проверены" not in rep.build_summary(day())


def test_summary_second_line_is_day_type_and_rate():
    lines = rep.build_summary(day()).split("\n")
    assert "отчёт за 24.08.2026 (данные за 23.08.2026)" in lines[0]
    assert lines[1].startswith("Воскресенье, выходной")
    assert "ставка 16%" in lines[1] and "25.07.2026" in lines[1]


def test_summary_without_context_still_builds():
    text = rep.build_summary(day(context=DayContext()))
    assert "тип дня: нет данных" in text.split("\n")[1]


def test_summary_content_and_marks():
    text = rep.build_summary(day())
    assert "1,23 млн ₽" in text
    assert "4,2%" in text
    assert "отмены 14 120" in text and "⚠️" in text
    assert "прирост −12 920" in text  # 1200 - 14120, считается, если net_growth нет
    assert "отмен: partner_telecom" in text
    assert "card 6,1%" in text
    assert "📐 Выручка 7 дн к прошлым 7: +120 тыс ₽" in text
    assert "partner_telecom" in text
    assert "—" not in text


def test_messages_are_separate_and_fit_telegram():
    r = day(checks=[CheckResult(2, "День загружен целиком", False, True, "нет платежей с 14:00 до 18:00")])
    msgs = rep.build_messages(r)
    assert len(msgs) == 3  # сводка, предупреждение о данных, алёрт
    assert msgs[1].startswith("🛑 Предупреждение о данных")
    assert "нет платежей с 14:00" in msgs[1] and "Что проверить" in msgs[1]
    assert msgs[2].startswith("🚨 Отмены")
    assert "Что изменилось: 14 120 при норме ~250 (×56)" in msgs[2]
    assert "partner_telecom" in msgs[2]
    assert all(len(m) <= rep.TELEGRAM_LIMIT for m in msgs)
    assert "бизнес-алёрты не запускались" in msgs[0]


def test_metric_level_check_marks_metric():
    r = day(checks=[CheckResult(7, "Выручка сходится с источником", False, False, "расхождение 3%",
                                metrics=("revenue",))])
    msgs = rep.build_messages(r)
    revenue_line = next(l for l in msgs[0].split("\n") if l.startswith("💰"))
    assert revenue_line.endswith("❔")
    assert "отдельные цифры под вопросом" in msgs[1]


def test_no_repeat_for_still_open_incident():
    inc = Incident("cancels_above_norm", "cancels", date(2026, 8, 22))
    msgs = rep.build_messages(day(incidents=IncidentUpdate(still_open=[inc])))
    assert len(msgs) == 1
    assert "Продолжаются" in msgs[0] and "с 22.08" in msgs[0]


def test_share_alert_shows_percent_not_zero():
    a = Anomaly("failed_share_above_norm", "failed_share", 0.09, 0.03, "Доля неуспешных платежей: 9,0% ⚠️")
    inc = Incident(a.key, a.metric, date(2026, 8, 24), reason=a.message)
    text = rep.build_alert(inc, day(anomalies=[a], incidents=IncidentUpdate(opened=[inc])))
    assert "Что изменилось: 9,0% при норме ~3,0% (×3,0)" in text


def test_build_report_joins_messages_and_draws_chart():
    report = rep.build_report(day(), params={})
    assert rep.split_messages(report.text) == rep.build_messages(day())
    assert report.chart_png and report.chart_png.startswith(b"\x89PNG")
    # одинаковые данные дают одинаковую картинку: иначе журнал дублей не сработает
    assert rep.build_report(day(), params={}).chart_png == report.chart_png


def test_report_without_factor_has_no_chart():
    assert rep.build_report(day(factor=None), params={}).chart_png is None
    assert rep.build_report(day(), params={"chart": False}).chart_png is None


def test_empty_day_still_has_report():
    """Если метрик за день нет, сводка всё равно строится."""
    report = rep.build_report(DayResult(report_date=date(2026, 3, 2)), params={})
    assert "Метрики за день не посчитаны" in report.text


# ---------------------------------------------------------------- Telegram


class FakeTelegram:
    def __init__(self, fail_on: int | None = None, status: int = 500):
        self.calls: list[tuple[str, httpx.Request]] = []
        self.fail_on = fail_on
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, request))
        if self.fail_on is not None and len(self.calls) == self.fail_on:
            return httpx.Response(self.status, json={"ok": False, "description": "Bad Request: chat not found"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls)}})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)


def test_send_report_order_and_no_duplicates(tmp_path):
    report = rep.build_report(day(), params={})
    journal = tmp_path / "sent.jsonl"
    fake = FakeTelegram()

    sent = telegram.send_report(report, token=TOKEN, chat_id="42", journal=journal, client=fake.client())
    assert sent == 3
    assert [m for m, _ in fake.calls] == ["sendMessage", "sendPhoto", "sendMessage"]

    # повторный запуск того же дня: ничего не уходит
    again = telegram.send_report(report, token=TOKEN, chat_id="42", journal=journal, client=fake.client())
    assert again == 0
    assert len(fake.calls) == 3
    assert TOKEN not in journal.read_text(encoding="utf-8")


def test_resend_only_what_failed(tmp_path):
    report = rep.build_report(day(), params={})
    journal = tmp_path / "sent.jsonl"
    broken = FakeTelegram(fail_on=3, status=400)  # алёрт не ушёл
    with pytest.raises(telegram.TelegramError):
        telegram.send_report(report, token=TOKEN, chat_id="42", journal=journal, client=broken.client())

    fake = FakeTelegram()
    assert telegram.send_report(report, token=TOKEN, chat_id="42", journal=journal, client=fake.client()) == 1
    assert fake.calls[0][0] == "sendMessage"
    assert "🚨" in fake.calls[0][1].content.decode()


def test_retry_on_server_error(tmp_path):
    fake = FakeTelegram(fail_on=1, status=502)
    telegram.send_message(TOKEN, "42", "привет", client=fake.client())
    assert len(fake.calls) == 2


def test_error_text_has_no_token(tmp_path):
    def down(request):
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(down))
    with pytest.raises(telegram.TelegramError) as err:
        telegram.send_message(TOKEN, "42", "привет", client=client)
    assert TOKEN not in str(err.value)
    assert err.value.__cause__ is None or TOKEN not in str(err.value.__cause__)


def test_long_text_is_split():
    text = "\n".join(f"строка {i} " + "x" * 50 for i in range(200))
    parts = telegram.split_text(text)
    assert len(parts) > 1
    assert all(len(p) <= 4096 for p in parts)
    assert "\n".join(parts) == text


def test_requires_token_and_chat():
    with pytest.raises(telegram.TelegramError):
        telegram.send_report(Report(text="x"), token="", chat_id="42", journal=None)
