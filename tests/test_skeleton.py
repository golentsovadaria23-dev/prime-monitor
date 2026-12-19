"""Тесты каркаса: CLI, хранилище, pipeline без базы и сети, журнал без секретов."""

from datetime import date

import pytest

from prime import cli, pipeline, storage
from prime.log import mask_secrets
from prime.types import (
    Anomaly,
    CheckResult,
    DayResult,
    FactorResult,
    FactorStep,
    Incident,
    IncidentUpdate,
    MetricValue,
)

CONFIG = """
[period]
start = 2026-03-01
end = 2026-03-05
[storage]
path = "{db}"
[logging]
dir = "{logs}"
[report]
out = "stdout"
[alerts]
k = 3.0
"""


@pytest.fixture(autouse=True)
def offline_stages(monkeypatch):
    """Этапы, которым нужны база, сеть или Telegram, возвращают пустой результат.
    Инциденты и сводка настоящие."""
    empty = {
        "key_rate": None, "day_type": None, "checks": [], "metrics": [], "factor": None,
        "rules": [], "send_report": None, "on_alert": None, "on_data_failure": None,
    }
    monkeypatch.setattr(pipeline, "_resolved", {
        name: lambda *a, _value=value, **k: list(_value) if isinstance(_value, list) else _value
        for name, value in empty.items()
    })
    monkeypatch.setattr(cli, "_engine", lambda secrets: None)


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    monkeypatch.delenv("PRIME_DSN", raising=False)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(db=(tmp_path / "prime.db").as_posix(), logs=(tmp_path / "logs").as_posix()), encoding="utf-8")
    return path


@pytest.fixture
def store():
    conn = storage.connect(":memory:")
    yield conn
    conn.close()


def processed(db) -> list[str]:
    conn = storage.connect(db)
    try:
        return [r[0] for r in conn.execute("select report_date from processed_days order by 1")]
    finally:
        conn.close()


# ---------------------------------------------------------------- CLI


def test_report_date_stdout(cfg_path, capsys):
    assert cli.main(["--config", str(cfg_path), "report", "--date", "2026-03-02"]) == 0
    assert "отчёт за 02.03.2026 (данные за 01.03.2026)" in capsys.readouterr().out
    assert processed(cfg_path.parent / "prime.db") == ["2026-03-02"]


def test_next_continues_from_first_gap(cfg_path):
    args = ["--config", str(cfg_path), "report"]
    assert cli.main(args + ["--date", "2026-03-01", "--no-send"]) == 0
    assert cli.main(args + ["--date", "2026-03-03", "--no-send"]) == 0
    assert cli.main(args + ["--next", "--no-send"]) == 0
    assert processed(cfg_path.parent / "prime.db") == ["2026-03-01", "2026-03-02", "2026-03-03"]


def test_next_when_all_done(cfg_path):
    args = ["--config", str(cfg_path), "report"]
    assert cli.main(args + ["--start", "2026-03-01", "--end", "2026-03-05", "--no-send"]) == 0
    assert cli.main(args + ["--next"]) == 0
    assert len(processed(cfg_path.parent / "prime.db")) == 5


@pytest.mark.parametrize(
    "argv",
    [
        ["report"],
        ["report", "--date", "2026-03-01", "--next"],
        ["report", "--start", "2026-03-01"],
        ["report", "--end", "2026-03-01"],
        ["report", "--start", "2026-03-05", "--end", "2026-03-01"],
        ["report", "--date", "01.03.2026"],
    ],
)
def test_bad_arguments(cfg_path, argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(cfg_path)] + argv)
    assert exc.value.code == 2


def test_failed_day_is_not_marked(cfg_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("connection to postgresql://u:secret@host failed")

    monkeypatch.setitem(pipeline._resolved, "metrics", boom)
    assert cli.main(["--config", str(cfg_path), "report", "--date", "2026-03-02"]) == 1
    db = cfg_path.parent / "prime.db"
    assert processed(db) == []
    conn = storage.connect(db)
    status, error = conn.execute("select status, error from runs").fetchone()
    assert status == "failed" and "secret" not in error
    log_text = (cfg_path.parent / "logs" / "prime.log").read_text(encoding="utf-8")
    assert "secret" not in log_text and "u:***@host" in log_text


# ---------------------------------------------------------------- хранилище


def sample_result(d: date, value: float, incident: bool = True) -> DayResult:
    return DayResult(
        report_date=d,
        checks=[CheckResult(1, "даты на месте", True, True)],
        metrics=[
            MetricValue("revenue", "day", value),
            MetricValue("cancels", "day", 10, {"channel": "без канала"}),
        ],
        factor=FactorResult(100, 120, [FactorStep("active_subs", 5), FactorStep("avg_payment", 15)]),
        incidents=IncidentUpdate(opened=[Incident("cancels_above_norm", "cancels", d, reason="x")] if incident else []),
    )


def test_save_day_twice_replaces(store):
    d = date(2026, 3, 2)
    storage.save_day(store, sample_result(d, 1.0), None)
    storage.save_day(store, sample_result(d, 2.0), None)
    rows = store.execute("select value from metrics_daily where name = 'revenue'").fetchall()
    assert [r[0] for r in rows] == [2.0]
    assert store.execute("select count(*) from incidents").fetchone()[0] == 1
    assert store.execute("select count(*) from processed_days").fetchone()[0] == 1
    assert store.execute("select count(*) from metrics_daily where name like 'factor%'").fetchone()[0] == 4


def test_save_day_is_atomic(store):
    bad = sample_result(date(2026, 3, 2), 1.0)
    bad.checks.append(CheckResult(1, "дубль ключа", True, True))  # нарушит primary key
    with pytest.raises(Exception):
        storage.save_day(store, bad, None)
    assert store.execute("select count(*) from metrics_daily").fetchone()[0] == 0
    assert not storage.is_processed(store, date(2026, 3, 2))


def test_metric_history_has_no_future(store):
    for day in (1, 2, 3, 4):
        storage.save_day(store, sample_result(date(2026, 3, day), float(day), incident=False), None)
    hist = storage.metric_history(store, "revenue", before=date(2026, 3, 3), days=7)
    assert hist == [(date(2026, 3, 1), 1.0), (date(2026, 3, 2), 2.0)]
    by_channel = storage.metric_history(store, "cancels", date(2026, 3, 5), 7, dims={"channel": "без канала"})
    assert len(by_channel) == 4


def test_external_cache(store):
    assert storage.get_external(store, "cbr_key_rate", date(2026, 3, 1)) is None
    storage.put_external(store, "cbr_key_rate", date(2026, 3, 1), {"rate": 16.0})
    storage.put_external(store, "cbr_key_rate", date(2026, 3, 1), {"rate": 17.0})
    assert storage.get_external(store, "cbr_key_rate", date(2026, 3, 1)) == {"rate": 17.0}


# ---------------------------------------------------------------- pipeline


def test_untrusted_day_skips_rules(store, monkeypatch):
    called = []
    monkeypatch.setitem(
        pipeline._resolved, "checks",
        lambda *a, **k: [CheckResult(2, "день целиком", False, True, "нет платежей в 03:00")],
    )
    monkeypatch.setitem(pipeline._resolved, "rules", lambda *a, **k: called.append(1) or [])
    res = pipeline.run_day(date(2026, 3, 2), engine=None, store=store, options=pipeline.RunOptions(send=False))
    assert not res.day_trusted and called == []
    assert "недостоверны" in res.report.text


def test_incident_is_reported_once(store, monkeypatch, tmp_path):
    alerts = []
    anomaly = Anomaly("cancels_above_norm", "cancels", 14120, 250, "Отмены: 14 120 ⚠")
    monkeypatch.setitem(pipeline._resolved, "rules", lambda *a, **k: [anomaly])
    monkeypatch.setitem(pipeline._resolved, "on_alert", lambda inc, res, **k: alerts.append((inc.key, inc.id)))
    opts = pipeline.RunOptions(out="file", out_dir=tmp_path)
    for day in (2, 3):
        pipeline.run_day(date(2026, 3, day), engine=None, store=store, options=opts)
    assert [k for k, _ in alerts] == ["cancels_above_norm"]
    saved = store.execute("select id from incidents where key = 'cancels_above_norm'").fetchone()[0]
    assert alerts[0][1] == saved  # хук получает инцидент уже с id из data/prime.db
    monkeypatch.setitem(pipeline._resolved, "rules", lambda *a, **k: [])
    res = pipeline.run_day(date(2026, 3, 4), engine=None, store=store, options=opts)
    assert [i.key for i in res.incidents.closed] == ["cancels_above_norm"]
    assert storage.open_incidents(store) == []


def test_failing_hook_does_not_fail_saved_day(store, monkeypatch, tmp_path):
    anomaly = Anomaly("cancels_above_norm", "cancels", 14120, 250, "Отмены: 14 120 ⚠")
    monkeypatch.setitem(pipeline._resolved, "rules", lambda *a, **k: [anomaly])

    def boom(inc, res, **k):
        raise RuntimeError("агент недоступен")

    monkeypatch.setitem(pipeline._resolved, "on_alert", boom)
    opts = pipeline.RunOptions(out="file", out_dir=tmp_path)
    pipeline.run_day(date(2026, 3, 2), engine=None, store=store, options=opts)
    assert storage.is_processed(store, date(2026, 3, 2))


def test_rerun_keeps_incident(store, monkeypatch):
    """Повторный запуск дня, в который открылся инцидент, его не теряет."""
    fired = {date(2026, 8, 23), date(2026, 8, 24)}
    monkeypatch.setitem(
        pipeline._resolved, "rules",
        lambda r, **k: [Anomaly("cancels_above_norm", "cancels", 14000, 250, "x")] if r.report_date in fired else [],
    )
    opts = pipeline.RunOptions(send=False)

    def run(day):
        pipeline.run_day(day, engine=None, store=store, options=opts)
        return [tuple(r) for r in store.execute("select opened_on, closed_on from incidents order by opened_on")]

    assert run(date(2026, 8, 23)) == run(date(2026, 8, 23)) == [("2026-08-23", None)]
    assert run(date(2026, 8, 24)) == run(date(2026, 8, 24)) == [("2026-08-23", None)]
    assert run(date(2026, 6, 10)) == [("2026-08-23", None)]  # прошлая дата не закрывает будущий инцидент
    assert run(date(2026, 8, 25)) == run(date(2026, 8, 25)) == [("2026-08-23", "2026-08-25")]


def test_days_out_of_order_keep_one_open_incident(store, monkeypatch):
    monkeypatch.setitem(pipeline._resolved, "rules",
                        lambda r, **k: [Anomaly("cancels_above_norm", "cancels", 14000, 250, "x")])
    opts = pipeline.RunOptions(send=False)
    for day in (24, 23, 24):
        pipeline.run_day(date(2026, 8, day), engine=None, store=store, options=opts)
    rows = [tuple(r) for r in store.execute("select opened_on, status from incidents")]
    assert rows == [("2026-08-23", "open")]


# ---------------------------------------------------------------- журнал


def test_mask_secrets():
    s = mask_secrets(
        "postgresql+psycopg://alice:p@ss@62.83.95.62:5432/prime "
        "https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/sendMessage "
        "token=abc123"
    )
    assert "p@ss" not in s.replace("alice:***@", "")
    assert "AAHdq" not in s and "abc123" not in s


def test_untrusted_day_keeps_incidents_open(store, monkeypatch):
    anomaly = Anomaly("cancels_above_norm", "cancels", 14120, 250, "Отмены ⚠")
    opts = pipeline.RunOptions(send=False)
    monkeypatch.setitem(pipeline._resolved, "rules", lambda *a, **k: [anomaly])
    pipeline.run_day(date(2026, 3, 2), engine=None, store=store, options=opts)
    monkeypatch.setitem(
        pipeline._resolved, "checks", lambda *a, **k: [CheckResult(1, "даты на месте", False, True)]
    )
    res = pipeline.run_day(date(2026, 3, 3), engine=None, store=store, options=opts)
    assert res.incidents.closed == []
    assert [i.key for i in storage.open_incidents(store)] == ["cancels_above_norm"]


# ---------------------------------------------------------------- алёрт о сбое


@pytest.fixture
def sent_alerts(monkeypatch):
    """Перехват алёртов о сбое: вместо Telegram складываем (текст, чаты)."""
    from prime.notify import failure

    sent = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAFakeTokenForTestsOnly_abcdefghijklmn")
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", "-1001,42")
    monkeypatch.setattr(failure, "send_failure_alert",
                        lambda text, *, token, chat_ids: sent.append((text, list(chat_ids))) or len(chat_ids))
    return sent


@pytest.mark.parametrize("extra", [[], ["--no-send"]])
def test_failed_day_sends_alert_to_all_chats(cfg_path, monkeypatch, sent_alerts, extra):
    def boom(*a, **k):
        raise RuntimeError("connection to postgresql://u:secret@host failed")

    monkeypatch.setitem(pipeline._resolved, "metrics", boom)
    assert cli.main(["--config", str(cfg_path), "report", "--date", "2026-03-02", *extra]) == 1
    [(text, chats)] = sent_alerts
    assert chats == ["-1001", "42"]
    assert "АЛЁРТ" in text
    assert "02.03.2026 (данные за 01.03.2026)" in text
    assert "расчёт метрик (metrics)" in text
    assert "RuntimeError" in text and "secret" not in text and "u:***@host" in text
    assert "--date 2026-03-02" in text  # как повторить


def test_alert_in_range_says_what_is_left(cfg_path, monkeypatch, sent_alerts):
    calls = []

    def boom_on_second(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("bad data")
        return []

    monkeypatch.setitem(pipeline._resolved, "checks", boom_on_second)
    code = cli.main(["--config", str(cfg_path), "report", "--start", "2026-03-01", "--end", "2026-03-05", "--no-send"])
    assert code == 1
    [(text, _)] = sent_alerts
    assert "02.03.2026" in text and "проверки качества данных (checks)" in text
    assert "ещё 3 дн." in text


def test_no_alert_when_all_ok(cfg_path, sent_alerts):
    assert cli.main(["--config", str(cfg_path), "report", "--date", "2026-03-02", "--no-send"]) == 0
    assert sent_alerts == []


def test_alert_for_next_says_it_will_retry():
    from prime.notify.failure import build_failure_text

    text = build_failure_text(date(2026, 8, 24), "OperationalError: timeout", stage="save_day", mode="next", host="srv")
    assert "по расписанию (--next), сервер srv" in text
    assert "возьмёт этот же день снова" in text
    assert "запись в data/prime.db" in text


def test_failure_alert_survives_telegram_down(monkeypatch):
    from prime.notify import failure, telegram

    def down(*a, **k):
        raise telegram.TelegramError("сетевая ошибка")

    monkeypatch.setattr(telegram, "send_message", down)
    assert failure.send_failure_alert("x", token="t", chat_ids=["1", "2"]) == 0
    assert failure.send_failure_alert("x", token=None, chat_ids=["1"]) == 0
