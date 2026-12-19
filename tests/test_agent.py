"""Тесты агента: контекст, инструменты, диаграммы, память диалога, хуки, факты. Без сети и модели."""

import json
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from prime import pipeline, storage
from prime.agent import llm as llm_module
from prime.agent.charts import ChartError, render
from prime.agent.context import build_context, drift, parse_schema
from prime.agent.lock import model_lock
from prime.agent.tools import HIDDEN, PRIME_TABLES, SCHEMA_DOC, Toolbox, cell, references, table_text
from prime.bot.agent import Answer
from prime.bot.dialogs import Dialogs
from prime.bot.listener import BUSY, Reply, Worker
from prime.investigator import facts
from prime.investigator.agent import Case, Finding, load_case
from prime.notify import hooks, telegram
from prime.types import CheckResult, DayResult, Incident

PNG = b"\x89PNG"


# ---------------------------------------------------------------- контекст


def test_schema_doc_describes_every_table():
    described = parse_schema(SCHEMA_DOC.read_text(encoding="utf-8"))
    assert set(PRIME_TABLES) <= set(described)
    assert [c for c, _, _ in described["payments"]] == [
        "payment_id", "subscription_id", "paid_at", "amount", "status", "payment_method"]
    assert {"valid_from", "valid_to"} <= {c for c, _, _ in described["tariffs"]}


def test_drift_reports_changed_columns():
    described = parse_schema(SCHEMA_DOC.read_text(encoding="utf-8"))
    live = {t: [c for c, _, _ in described[t]] for t in PRIME_TABLES}
    assert drift(described, live) == []
    live["payments"] = [c for c in live["payments"] if c != "amount"] + ["currency"]
    assert drift(described, live) == ["в payments нет колонки amount", "в payments появилась колонка currency"]
    assert drift(described, {}) == []  # база недоступна: сверять не с чем


def test_context_comes_from_project_files(tmp_path):
    text = build_context(engine=None, db_path=tmp_path / "prime.db", params={"checks": {"empty_hours": 5}})
    assert "нет 5 обычно активных часов" in text  # порог из config.toml
    assert "cancels_above_norm" in text and "churn_7d" in text and "subs_active.sql" in text
    assert "текст обращения" not in text


# ---------------------------------------------------------------- инструменты


def test_ids_are_hidden():
    uid = uuid4()
    assert cell(uid) == HIDDEN
    assert str(uid) not in cell(f"подписка {uid}")


def test_table_text_says_when_cut():
    assert "не весь результат" in table_text(["n"], [(i,) for i in range(201)])
    assert "(пусто)" in table_text(["n"], [])


def test_read_log_filters(tmp_path):
    (tmp_path / "prime.log").write_text(
        "2026-12-19 06:15:00,000 INFO prime.pipeline: День 2026-04-15: старт\n"
        "2026-12-19 06:15:09,000 ERROR prime.cli: День 2026-04-15: сбой\nTraceback: boom\n"
        "2026-12-20 06:15:00,000 INFO prime.pipeline: День 2026-04-16: старт\n", encoding="utf-8")
    tools = Toolbox(engine=None, db_path=tmp_path / "x.db", log_dir=tmp_path)
    out = tools.run("read_log", {"contains": "2026-04-15", "level": "ERROR"})
    assert "сбой" in out and "Traceback: boom" in out and "старт" not in out
    assert "04-16" not in tools.run("read_log", {"until": "2026-12-19"})


def test_unknown_tool_and_reference(tmp_path):
    tools = Toolbox(engine=None, db_path=tmp_path / "x.db")
    assert "нет инструмента" in tools.run("fetch_prime", {})
    assert "нет справочника" in tools.run("read_reference", {"name": "../../.env"})
    assert "subs_active.sql" in references()


# ---------------------------------------------------------------- диаграммы

TEXTS = {"title": "Заголовок", "caption": "По горизонтали дни, по вертикали число. Смотрите на последний столбец: там провал."}


def test_chart_renders_png():
    chart = render(["d", "n"], [(date(2026, 8, i), i) for i in range(1, 9)], kind="line", x="d", y=["n"],
                   mark_x="2026-08-03", **TEXTS)
    assert chart.png.startswith(PNG)


def test_chart_single_point_series_become_categories(monkeypatch):
    """Модель задала таблицы рядами, а число осью: таблицы должны оказаться на оси."""
    from prime.agent import charts

    seen = {}
    real = charts._series
    monkeypatch.setattr(charts, "_series", lambda c, r, x, y, s: seen.update(x=x, s=s) or real(c, r, x, y, s))
    render(["t", "n"], [("payments", 0), ("tickets", 336)], kind="barh", x="n", y=["n"], series="t", **TEXTS)
    assert seen == {"x": "t", "s": None}


@pytest.mark.parametrize("bad", [
    {"y": ["нет такой"]}, {"caption": ""}, {"caption": "видно обрыв"}, {"kind": "pie"}, {"rows": []}, {"rows": [("a", 1), ("a", 2)]},
])
def test_chart_errors_go_to_model(bad):
    args = {"rows": [("a", 1), ("b", 2)], "kind": "bar", "x": "k", "y": ["n"], **TEXTS} | bad
    with pytest.raises(ChartError):
        render(["k", "n"], args.pop("rows"), **args)


def test_empty_day_returns_to_axis():
    """GROUP BY не выдаёт день без строк, а на диаграмме сбоя он главный."""
    from prime.agent.charts import fill_days

    rows = [(date(2026, 4, d), 6000) for d in (10, 11, 13)]
    filled, missing = fill_days(["d", "n"], rows, "d", ["n"], None, until=date(2026, 4, 14))
    assert missing == [date(2026, 4, 12), date(2026, 4, 14)]
    assert filled[2] == (date(2026, 4, 12), 0) and filled[-1] == (date(2026, 4, 14), 0)
    money = [(d, n / 7) for d, n in rows]
    assert fill_days(["d", "n"], money, "d", ["n"], None)[0][2][1] is None  # сумма: пропуск, а не ноль
    weeks = [(date(2026, 4, d), 1) for d in (1, 8, 15)]
    assert fill_days(["d", "n"], weeks, "d", ["n"], None) == (weeks, [])


# ---------------------------------------------------------------- модель


def _llm(handler, **kw):
    settings = llm_module.LLMSettings(base_url="http://m/v1", model="m", **kw)
    return settings, httpx.Client(transport=httpx.MockTransport(handler))


def test_num_ctx_goes_to_native_ollama_api():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "**42** `шт`"}})

    settings, client = _llm(handler, num_ctx=65536)
    text = llm_module.run_loop([{"role": "user", "content": "?"}], Toolbox(engine=None, db_path=Path("x")),
                               settings, client=client)
    assert text == "42 шт"
    assert seen[0][0] == "/api/chat" and seen[0][1]["options"]["num_ctx"] == 65536


def test_endless_thinking_continues_without_it():
    thinks = []

    def handler(request):
        body = json.loads(request.content)
        thinks.append(body["think"])
        assert body["tools"]  # инструменты остаются доступны
        return httpx.Response(200, json={"message": {"content": "" if body["think"] else "ответ"}})

    settings, client = _llm(handler, num_ctx=1000)
    assert llm_module.run_loop([], Toolbox(engine=None, db_path=Path("x")), settings, client=client) == "ответ"
    assert thinks == [True, False]


def test_markdown_table_becomes_list():
    text = llm_module.plain("Итог:\n\n| Канал | N |\n|---|---|\n| organic | 612 |\n| crm | 310 |\n\nКонец")
    assert text == "Итог:\n\n• organic: 612\n• crm: 310\n\nКонец"


def test_cut_tool_call_is_retried_without_thinking():
    thinks = []

    def handler(request):
        thinks.append(json.loads(request.content)["think"])
        if thinks[-1]:
            return httpx.Response(500, json={"error": "llama-server returned invalid tool call arguments"})
        return httpx.Response(200, json={"message": {"content": "ответ"}})

    settings, client = _llm(handler, num_ctx=1000)
    assert llm_module.run_loop([], Toolbox(engine=None, db_path=Path("x")), settings, client=client) == "ответ"
    assert thinks == [True, False]


def test_model_lock_reports_busy(tmp_path):
    busy, held, release = [], threading.Event(), threading.Event()

    def hold():
        with model_lock(tmp_path / "a.lock"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    with model_lock(tmp_path / "a.lock", wait=5, on_busy=lambda: (busy.append(1), release.set())):
        pass
    t.join()
    assert busy == [1]


# ---------------------------------------------------------------- память диалога


def test_dialog_chain(tmp_path):
    d = Dialogs(tmp_path / "d.db")
    d.add("1", 10, None, "user", "выручка 23.08?")
    d.add("1", 11, 10, "assistant", "1,9 млн")
    d.add("1", 12, 11, "user", "а 22.08?")
    assert d.chain("1", 12) == [("user", "выручка 23.08?"), ("assistant", "1,9 млн"), ("user", "а 22.08?")]
    assert d.chain("2", 12) == []  # чужой чат переписку не видит
    assert d.chain("1", 99, "сводка") == [("assistant", "сводка")]


def test_worker_remembers_queues_and_sends_charts(tmp_path):
    sent, histories = [], []
    gate = threading.Event()

    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method != "sendChatAction":
            body = {} if method == "sendPhoto" else json.loads(request.content)
            sent.append((method, body.get("text")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 100 + len(sent)}})

    def ask(question, *, history, on_busy):
        gate.wait(5)
        histories.append(history)
        chart = render(["k", "n"], [("a", 1)], kind="bar", x="k", y=["n"], **TEXTS)
        return Answer(f"ответ: {question}", [chart] if question == "один" else [])

    worker = Worker(httpx.Client(transport=httpx.MockTransport(handler)), "1:x", ask, Dialogs(tmp_path / "d.db"))
    worker.submit(Reply("5", "", reply_to=1, ask="один", parent=50, parent_text="сводка за день"))
    worker.submit(Reply("5", "", reply_to=2, ask="два"))
    gate.set()
    worker.close(wait=True)
    assert sent == [("sendMessage", BUSY), ("sendMessage", "ответ: один"), ("sendPhoto", None),
                    ("sendMessage", "ответ: два")]
    assert histories == [[("assistant", "сводка за день")], []]
    chain = Dialogs(tmp_path / "d.db").chain("5", 102)
    assert chain == [("assistant", "сводка за день"), ("user", "один"), ("assistant", "ответ: один")]


# ---------------------------------------------------------------- факты

DAY = date(2026, 8, 30)


def _profile(**special):
    """70 одинаковых дней по 10 событий в час, кроме заданных."""
    out = {DAY - timedelta(days=i): [10] * 24 for i in range(70)}
    return out | {date.fromisoformat(k.replace("d", "").replace("_", "-")): v for k, v in special.items()}


def test_onset_of_full_outage_and_series():
    assert facts.find_onset(_profile(d2026_08_30=[0] * 24), DAY) == datetime(2026, 8, 30, tzinfo=UTC)
    two = _profile(d2026_08_29=[10] * 12 + [0] * 12, d2026_08_30=[0] * 24)
    assert facts.find_onset(two, DAY) == datetime(2026, 8, 29, 12, tzinfo=UTC)


def test_onset_of_break_and_spike():
    assert facts.find_onset(_profile(d2026_08_30=[10] * 15 + [0] * 9), DAY).hour == 15
    assert facts.find_onset(_profile(d2026_08_30=[10] * 7 + [500] * 17), DAY).hour == 7


def test_normal_day_has_no_onset():
    profile = _profile(d2026_08_30=[11] * 24)
    assert facts.find_onset(profile, DAY) is None
    [fact] = facts.source_facts({"payments": profile}, DAY)
    assert "в норме" in fact.line() and not fact.broken


# ---------------------------------------------------------------- хуки и хранилище


@pytest.fixture
def store(tmp_path):
    conn = storage.connect(tmp_path / "prime.db")
    yield conn
    conn.close()


def _run(store, monkeypatch, tmp_path, day, failed, **kw):
    """День с проваленными проверками. Возвращает проверки, с которыми вызван хук."""
    calls = []
    checks = [CheckResult(i, f"проверка {i}", i not in failed, i <= 3) for i in range(1, 10)]
    monkeypatch.setitem(pipeline._resolved, "checks", lambda *a, **k: checks)
    for name, value in (("metrics", []), ("factor", None), ("key_rate", None), ("day_type", None), ("rules", [])):
        monkeypatch.setitem(pipeline._resolved, name, lambda *a, _r=value, **k: _r)
    monkeypatch.setitem(pipeline._resolved, "on_data_failure",
                        lambda new, res, **k: calls.append([c.check_id for c in new]))
    options = pipeline.RunOptions(**({"out": "file", "out_dir": tmp_path} | kw))
    pipeline.run_day(day, engine=None, store=store, options=options)
    return calls


def test_data_failure_hook_once_per_series(store, monkeypatch, tmp_path):
    run = lambda d, failed, **kw: _run(store, monkeypatch, tmp_path, date(2026, 4, d), failed, **kw)  # noqa: E731
    assert run(14, set()) == []
    assert run(15, {1}) == [[1]]
    assert run(16, {1}) == []  # та же проверка второй день подряд
    assert run(17, {1, 7}) == [[7]]  # добавился новый сбой
    assert run(18, set()) == []
    assert run(19, {1}, send=False) == []


def test_report_without_agent_runs_no_hooks(store, monkeypatch, tmp_path):
    assert _run(store, monkeypatch, tmp_path, date(2026, 4, 15), {1}, agent=False) == []
    assert storage.is_processed(store, date(2026, 4, 15))  # сам отчёт посчитан
    assert (tmp_path / "report_2026-04-15.txt").exists()


@pytest.mark.parametrize("argv, env, on", [
    (["report", "--next"], None, True), (["report", "--next", "--no-agent"], None, False),
    (["bot", "--no-agent"], None, False), (["bot"], "0", False), (["bot"], "off", False),
    (["report", "--next"], "1", True), (["report", "--next"], "", True),
])
def test_agent_switch(monkeypatch, argv, env, on):
    from prime import cli, settings

    monkeypatch.setattr(settings, "load_dotenv", lambda *a: None)
    monkeypatch.delenv("AGENT_ENABLED", raising=False)
    if env is not None:
        monkeypatch.setenv("AGENT_ENABLED", env)
    assert cli._agent_on(cli.build_parser().parse_args(argv), settings.load_secrets()) is on


def test_bot_without_agent_touches_neither_model_nor_base(monkeypatch, tmp_path):
    from prime import cli, settings
    from prime.bot import listener

    got = {}
    monkeypatch.setattr(listener, "run", lambda **kw: got.update(kw))
    monkeypatch.setattr(cli, "_engine", lambda s: pytest.fail("без агента база боту не нужна"))
    args = cli.build_parser().parse_args(["bot", "--no-agent"])
    cfg = settings.load_config(Path("config.toml"))
    assert cli.cmd_bot(args, cfg, settings.Secrets(prime_dsn="x", telegram_token="1:x")) == 0
    assert "выключен" in got["ask"]("вопрос", history=[], on_busy=None).text


def test_hook_starts_separate_process(monkeypatch, tmp_path):
    started = []

    class Proc:
        pid = 1

    monkeypatch.setattr(hooks.subprocess, "Popen", lambda cmd, **k: started.append(cmd) or Proc())
    params = {"out": "stdout", "config_path": "c.toml", "log_dir": tmp_path}
    incident = Incident("cancels_above_norm", "cancels", DAY, id=7)
    hooks.on_alert(incident, DayResult(DAY), params=params)
    assert started[0][2:] == ["prime.investigator", "--incident", "7", "--out", "file", "--config", "c.toml"]
    hooks.on_data_failure([], DayResult(DAY), params=params | {"enabled": False})
    assert len(started) == 1


def test_investigation_is_not_repeated(store):
    first = storage.start_investigation(store, "data", DAY)
    assert first and storage.start_investigation(store, "data", DAY) is None  # ещё идёт
    storage.finish_investigation(store, first, "failed")
    assert storage.start_investigation(store, "data", DAY) == first  # упавшее можно повторить
    storage.finish_investigation(store, first, "done", "вывод")
    assert storage.start_investigation(store, "data", DAY) is None
    assert storage.start_investigation(store, "data", DAY, force=True) == first


def test_load_case(store, monkeypatch, tmp_path):
    _run(store, monkeypatch, tmp_path, date(2026, 4, 15), {1})
    _run(store, monkeypatch, tmp_path, date(2026, 6, 10), set())
    case = load_case(store, report_date=date(2026, 4, 15))
    assert case.day == date(2026, 4, 14) and case.subject == "data"
    with pytest.raises(ValueError, match="расследовать нечего"):
        load_case(store, report_date=date(2026, 6, 10))


def test_finding_without_model_keeps_numbers():
    text = Finding("Расследование", "", ["payments: 0"], note="Вывода нет: модель недоступна").text()
    assert "модель недоступна" in text and "payments: 0" in text
    assert Case(DAY, failed={1: "пусто"}).reason().endswith("1 (пусто)")


def test_investigation_replies_to_summary(tmp_path):
    journal = telegram.SentJournal(tmp_path / "j.jsonl")
    journal.add("k1", "📊 ПРАЙМ · отчёт за 15.04.2026 (данные за 14.04.2026)", chat_id="5", message_id=77)
    path = tmp_path / "j.jsonl"
    assert telegram.summary_message_id("5", date(2026, 4, 15), path) == 77
    assert telegram.summary_message_id("6", date(2026, 4, 15), path) is None
    assert telegram.summary_message_id("5", date(2026, 4, 14), path) is None


def _investigate(monkeypatch, store, tmp_path, handler):
    from prime.investigator import agent

    sources = [facts.SourceFact("payments", 0, 6000.0, datetime(2026, 4, 14, tzinfo=UTC))]
    monkeypatch.setattr(agent, "collect", lambda *a, **k: (sources, "ФАКТЫ"))
    monkeypatch.setattr(agent, "build_context", lambda **k: "КОНТЕКСТ")
    settings, client = _llm(handler, num_ctx=1000)
    return agent.investigate(Case(date(2026, 4, 15), failed={1: "пусто"}), engine=None, store=store,
                             db_path=tmp_path / "prime.db", llm=settings, client=client)[0]


def test_investigation_checks_then_asks_for_chart_then_writes(store, monkeypatch, tmp_path):
    asked = []

    def handler(request):
        asked.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"message": {"content": "готово" if len(asked) < 3 else "Что случилось: сбой"}})

    finding = _investigate(monkeypatch, store, tmp_path, handler)
    assert asked[0].startswith("ФАКТЫ") and "make_chart" in asked[1] and asked[2].startswith("Шаг 2")
    assert finding.summary == "Что случилось: сбой"
    assert "0 при обычных 6 000 (-100%)" in finding.text()


def test_investigation_survives_dead_model(store, monkeypatch, tmp_path):
    finding = _investigate(monkeypatch, store, tmp_path, lambda r: httpx.Response(503))
    assert "Вывода нет" in finding.note and "0 при обычных 6 000" in finding.text()
