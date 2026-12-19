"""Тесты бота: несколько чатов, приветствие, упоминания, агент без сети."""

import json
import sqlite3

import httpx
import pytest

from prime import report as rep
from prime.agent.tools import Toolbox, check_prime
from prime.bot import agent, listener
from prime.bot.listener import BotIdentity, handle_update
from prime.notify import telegram
from prime.settings import merge_chat_ids, parse_chat_ids
from prime.types import Report

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmn"
BOT = BotIdentity(id=777, username="prime_monitor_bot")
GROUP = -1001234


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)


class FakeTelegram:
    def __init__(self, fail_chat: str | None = None, updates: list | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.fail_chat = fail_chat
        self.updates = updates or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            body = {"chat_id": request.content.decode(errors="ignore")}
        self.calls.append((method, body))
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": BOT.id, "username": BOT.username}})
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self.updates})
        if self.fail_chat and str(body.get("chat_id")) == self.fail_chat:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls)}})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


# ---------------------------------------------------------------- chat_id списком


def test_parse_chat_ids():
    assert parse_chat_ids(None) == ()
    assert parse_chat_ids("") == ()
    assert parse_chat_ids("-1001, 42 ,,-1001") == ("-1001", "42")
    assert parse_chat_ids(["-1001", 42]) == ("-1001", "42")
    assert merge_chat_ids(("1", "2"), ("2", "3")) == ("1", "2", "3")


def test_config_chat_id_array(tmp_path):
    from prime.settings import load_config

    path = tmp_path / "config.toml"
    path.write_text('[period]\nstart = 2026-02-01\nend = 2026-08-31\n[telegram]\nchat_id = ["-1001", "42"]\n',
                    encoding="utf-8")
    assert load_config(path).telegram_chat_ids == ("-1001", "42")


def test_report_goes_to_every_chat(tmp_path):
    fake = FakeTelegram()
    sent = telegram.send_report(Report(text="сводка"), token=TOKEN, chat_id=["1", "2", "3"],
                                journal=tmp_path / "j.jsonl", client=fake.client())
    assert sent == 3
    assert [b["chat_id"] for _, b in fake.calls] == ["1", "2", "3"]


def test_one_broken_chat_does_not_block_others(tmp_path):
    journal = tmp_path / "j.jsonl"
    fake = FakeTelegram(fail_chat="2")
    with pytest.raises(telegram.TelegramError, match="1 из 3"):
        telegram.send_report(Report(text="сводка"), token=TOKEN, chat_id=["1", "2", "3"],
                             journal=journal, client=fake.client())
    assert {b["chat_id"] for _, b in fake.calls} == {"1", "2", "3"}

    # повтор: досылается только в чат, где не дошло
    again = FakeTelegram()
    assert telegram.send_report(Report(text="сводка"), token=TOKEN, chat_id=["1", "2", "3"],
                                journal=journal, client=again.client()) == 1
    assert again.calls[0][1]["chat_id"] == "2"


def test_single_chat_string_still_works(tmp_path):
    fake = FakeTelegram()
    assert telegram.send_report(Report(text="x"), token=TOKEN, chat_id="42",
                                journal=None, client=fake.client()) == 1


# ---------------------------------------------------------------- приветствие и упоминания


def added(old="left", new="member", chat_id=GROUP):
    return {"update_id": 1, "my_chat_member": {
        "chat": {"id": chat_id, "type": "supergroup"},
        "old_chat_member": {"status": old}, "new_chat_member": {"status": new}}}


def msg(text, chat_id=GROUP, chat_type="supergroup", **extra):
    m = {"message_id": 10, "chat": {"id": chat_id, "type": chat_type}, "from": {"id": 1, "is_bot": False},
         "text": text}
    m.update(extra)
    return {"update_id": 2, "message": m}


def mention(text):
    at = f"@{BOT.username}"
    return msg(f"{at} {text}", entities=[{"type": "mention", "offset": 0, "length": len(at)}])


def test_greeting_when_added_tells_chat_id():
    [reply] = handle_update(added(), BOT, allowed=set())
    assert reply.chat_id == str(GROUP)
    assert "сервис алёртинга" in reply.text
    assert f"TELEGRAM_CHAT_IDS={GROUP}" in reply.text


def test_greeting_in_connected_chat():
    [reply] = handle_update(added(), BOT, allowed={str(GROUP)})
    assert "уже подключён" in reply.text
    assert "TELEGRAM_CHAT_IDS=" not in reply.text


def test_no_greeting_on_removal_or_promotion():
    assert handle_update(added(old="member", new="left"), BOT, set()) == []
    assert handle_update(added(old="member", new="administrator"), BOT, set()) == []


def test_chatid_command():
    [reply] = handle_update(msg(f"/chatid@{BOT.username}"), BOT, set())
    assert str(GROUP) in reply.text
    assert handle_update(msg("/chatid@other_bot"), BOT, set()) == []


def test_mention_goes_to_agent():
    [reply] = handle_update(mention("какая выручка была 24.08?"), BOT, {str(GROUP)})
    assert reply.ask == "какая выручка была 24.08?"
    assert reply.reply_to == 10


def test_ask_command_and_reply_to_bot():
    [r1] = handle_update(msg(f"/ask@{BOT.username} сколько инцидентов"), BOT, {str(GROUP)})
    assert r1.ask == "сколько инцидентов"
    [r2] = handle_update(msg("а вчера?", reply_to_message={"from": {"id": BOT.id}}), BOT, {str(GROUP)})
    assert r2.ask == "а вчера?"


def test_plain_message_ignored():
    assert handle_update(msg("обычный разговор"), BOT, {str(GROUP)}) == []
    assert handle_update(msg("@someone привет", entities=[{"type": "mention", "offset": 0, "length": 8}]),
                         BOT, {str(GROUP)}) == []


def test_agent_only_in_connected_chats():
    [reply] = handle_update(mention("выручка?"), BOT, allowed=set())
    assert reply.ask is None
    assert "не подключён" in reply.text


def test_private_chat_without_mention():
    [reply] = handle_update(msg("выручка?", chat_id=5, chat_type="private"), BOT, {"5"})
    assert reply.ask == "выручка?"


def test_listener_once_answers_and_saves_offset(tmp_path):
    fake = FakeTelegram(updates=[added(), mention("выручка?")])
    fake.updates[1]["update_id"] = 2
    listener.run(token=TOKEN, allowed_chats=lambda: {str(GROUP)}, ask=lambda q, **k: agent.Answer(f"ответ на {q}"),
                 state_path=tmp_path / "state.json", once=True, client=fake.client())
    texts = [b.get("text") for m, b in fake.calls if m == "sendMessage"]
    assert "уже подключён" in texts[0]
    assert texts[1] == "ответ на выручка?"
    assert json.loads((tmp_path / "state.json").read_text())["offset"] == 3


# ---------------------------------------------------------------- агент: инструменты


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "prime.db"
    conn = sqlite3.connect(path)
    conn.execute("create table metrics_daily (report_date text, name text, window text, dims text, value real)")
    conn.execute("insert into metrics_daily values ('2026-08-24', 'revenue', 'day', '{}', 1234567)")
    conn.commit()
    conn.close()
    return path


def test_query_monitor_reads(db):
    out = Toolbox(engine=None, db_path=db).query_monitor("select name, value from metrics_daily")
    assert "revenue | 1234567.00" in out


def test_query_monitor_is_read_only(db):
    tools = Toolbox(engine=None, db_path=db)
    assert tools.query_monitor("delete from metrics_daily").startswith("Ошибка")
    assert tools.query_monitor("select 1; delete from metrics_daily").startswith("Ошибка")
    # даже если запрос прошёл фильтр, база открыта на чтение
    out = tools.query_monitor("with x as (select 1) insert into metrics_daily select * from metrics_daily")
    assert "Ошибка" in out
    assert "1234567" in tools.query_monitor("select value from metrics_daily")


def test_prime_query_filter():
    assert check_prime("select count(*) from prime.payments") is None
    assert "не относится" in check_prime("select * from prime.assignments")
    assert check_prime("update prime.payments set amount = 0").startswith("Ошибка")


def test_answer_not_configured():
    with pytest.raises(agent.AgentError, match="LLM_BASE_URL"):
        agent.answer("выручка?", db_path=None, llm=agent.LLMSettings())


class FakeLLM:
    """OpenAI-совместимый /chat/completions: сначала вызов run_sql, потом ответ."""

    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if len(self.requests) == 1:
            msg = {"role": "assistant", "content": "", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "query_monitor", "arguments": json.dumps({"query": "select value from metrics_daily"})}}]}
        else:
            tool = body["messages"][-1]
            assert tool["role"] == "tool" and "1234567" in tool["content"]
            msg = {"role": "assistant", "content": "<think>считаю</think>Выручка за 23.08: 1 234 567 ₽"}
        return httpx.Response(200, json={"choices": [{"message": msg}]})


def test_answer_uses_tools(db):
    fake = FakeLLM()
    llm = agent.LLMSettings(base_url="http://llm.local/v1", model="qwen3:8b")
    text = agent.answer("выручка 24.08?", db_path=db, llm=llm,
                        client=httpx.Client(transport=httpx.MockTransport(fake)))
    assert text.text == "Выручка за 23.08: 1 234 567 ₽"
    assert fake.requests[0]["model"] == "qwen3:8b"
    assert {t["function"]["name"] for t in fake.requests[0]["tools"]} >= {"query_prime", "query_monitor", "make_chart"}


def test_answer_when_model_down(db):
    def down(request):
        raise httpx.ConnectError("refused")
    llm = agent.LLMSettings(base_url="http://llm.local/v1", model="m")
    with pytest.raises(agent.AgentError, match="недоступна"):
        agent.answer("?", db_path=db, llm=llm, client=httpx.Client(transport=httpx.MockTransport(down)))
