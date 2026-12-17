"""Бот в режиме прослушивания: prime bot.

Работает постоянно рядом с ежедневным prime report --next:

* Бота добавили в чат (или написали /start, /chatid): он рассказывает о себе
  и присылает chat_id этого чата с инструкцией, куда его вписать.
* Бота упомянули (@имя_бота вопрос), ответили на его сообщение, написали
  /ask вопрос или пишут ему в личку: вопрос уходит агенту (prime.bot.agent),
  ответ приходит ответом на сообщение.
* Агент отвечает только в подключённых чатах: тех, что перечислены в
  TELEGRAM_CHAT_IDS (.env) или [telegram] chat_id (config.toml). Иначе любой,
  кто добавит бота в свой чат, тратил бы ключ Anthropic и читал метрики.
  Список перечитывается на каждом сообщении, перезапуск бота не нужен.

Обновления забираются long polling (getUpdates), без вебхука: домашнему
серверу не нужен ни белый IP, ни открытый порт. Номер последнего
обработанного обновления хранится в data/bot_state.json, чтобы после
перезапуска не отвечать на одно и то же дважды.

Важно для групп: по умолчанию у бота включён privacy mode, и простые
сообщения с @упоминанием до него не доходят (доходят команды, ответы на его
сообщения и служебные события). Чтобы работали упоминания, в @BotFather:
/setprivacy → выбрать бота → Disable, затем удалить бота из группы и добавить
заново. Без этого работают /ask@имя_бота и ответы на сообщения бота.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from prime.notify.telegram import TelegramError, _call

log = logging.getLogger(__name__)

POLL_TIMEOUT = 50  # секунд long polling на один getUpdates
STATE_PATH = Path("data/bot_state.json")
COMMANDS_GREETING = {"/start", "/help", "/chatid"}
COMMAND_ASK = "/ask"


@dataclass(frozen=True)
class BotIdentity:
    id: int
    username: str


@dataclass(frozen=True)
class Reply:
    """Что отправить в ответ на обновление."""

    chat_id: str
    text: str
    reply_to: int | None = None
    ask: str | None = None  # вопрос агенту: text тогда не отправляется, вместо него ответ агента


# ---------------------------------------------------------------- тексты


def greeting(chat_id: str, connected: bool, bot: BotIdentity) -> str:
    lines = [
        "👋 Я бот мониторинга ПРАЙМ, сервис алёртинга.",
        "",
        "Каждый день присылаю сводку: выручку, платежи, подписки, отток и «деньги под угрозой», "
        "предупреждаю, если данным за день нельзя доверять, и пишу об аномалиях (алёрты). "
        "На быстрые вопросы по метрикам отвечает агент.",
        "",
        f"chat_id этого чата: {chat_id}",
    ]
    if connected:
        lines += ["✅ Этот чат уже подключён: сводки и алёрты будут приходить сюда."]
    else:
        lines += [
            "Чтобы получать сюда сводки, впишите его в .env на сервере:",
            f"TELEGRAM_CHAT_IDS={chat_id}",
            "Если чатов несколько, перечислите их через запятую: TELEGRAM_CHAT_IDS=-1001,-1002",
        ]
    lines += [
        "",
        "Вопрос агенту: упомяните меня и напишите вопрос "
        f"(@{bot.username} какая выручка была 24.08?), ответьте на моё сообщение "
        f"или напишите /ask вопрос.",
    ]
    return "\n".join(lines)


def not_connected(chat_id: str) -> str:
    return (
        "Этот чат не подключён к мониторингу, поэтому агент здесь не отвечает.\n"
        f"chat_id: {chat_id}\n"
        f"Добавьте его в TELEGRAM_CHAT_IDS в .env на сервере."
    )


# ---------------------------------------------------------------- разбор обновлений


def _command(text: str, bot: BotIdentity) -> tuple[str | None, str]:
    """('/ask', 'остаток') для '/ask@bot остаток'. Команда чужому боту даёт (None, text)."""
    if not text.startswith("/"):
        return None, text
    head, _, rest = text.partition(" ")
    cmd, _, target = head.partition("@")
    if target and target.lower() != bot.username.lower():
        return None, text
    return cmd.lower(), rest.strip()


def _mentions_bot(message: dict, bot: BotIdentity) -> bool:
    text = message.get("text") or message.get("caption") or ""
    for ent in message.get("entities") or message.get("caption_entities") or []:
        if ent.get("type") == "mention":
            mention = text[ent["offset"]: ent["offset"] + ent["length"]]
            if mention.lower() == f"@{bot.username.lower()}":
                return True
        if ent.get("type") == "text_mention" and (ent.get("user") or {}).get("id") == bot.id:
            return True
    return False


def _strip_mention(text: str, bot: BotIdentity) -> str:
    import re

    return re.sub(rf"@{re.escape(bot.username)}\b", "", text, flags=re.IGNORECASE).strip()


def handle_update(update: dict, bot: BotIdentity, allowed: set[str]) -> list[Reply]:
    """Решить, что ответить на одно обновление. Без сети: так проще тестировать."""
    # бота добавили в чат или повысили до админа
    member = update.get("my_chat_member")
    if member:
        chat_id = str(member["chat"]["id"])
        old = (member.get("old_chat_member") or {}).get("status")
        new = (member.get("new_chat_member") or {}).get("status")
        if new in ("member", "administrator") and old in (None, "left", "kicked"):
            return [Reply(chat_id, greeting(chat_id, chat_id in allowed, bot))]
        return []

    message = update.get("message")
    if not message:
        return []
    chat = message["chat"]
    chat_id = str(chat["id"])
    message_id = message.get("message_id")

    # бот среди добавленных участников (на случай, если my_chat_member не пришёл)
    if any(u.get("id") == bot.id for u in message.get("new_chat_members") or []):
        return []  # приветствие уже отправлено по my_chat_member

    text = (message.get("text") or "").strip()
    if not text or (message.get("from") or {}).get("is_bot"):
        return []

    cmd, rest = _command(text, bot)
    if cmd in COMMANDS_GREETING:
        return [Reply(chat_id, greeting(chat_id, chat_id in allowed, bot), reply_to=message_id)]

    private = chat.get("type") == "private"
    reply_to_bot = ((message.get("reply_to_message") or {}).get("from") or {}).get("id") == bot.id
    if cmd == COMMAND_ASK:
        question = rest
    elif private or reply_to_bot or _mentions_bot(message, bot):
        question = _strip_mention(text, bot)
    else:
        return []

    if chat_id not in allowed:
        return [Reply(chat_id, not_connected(chat_id), reply_to=message_id)]
    if not question:
        return [Reply(chat_id, "Напишите вопрос после упоминания, например: какая выручка была вчера?",
                      reply_to=message_id)]
    return [Reply(chat_id, "", reply_to=message_id, ask=question)]


# ---------------------------------------------------------------- цикл


def _load_offset(path: Path) -> int | None:
    try:
        return int(json.loads(path.read_text(encoding="utf-8"))["offset"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_offset(path: Path, offset: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"offset": offset}), encoding="utf-8")


def _send(client: httpx.Client, token: str, reply: Reply, text: str) -> None:
    data: dict[str, Any] = {"chat_id": reply.chat_id, "text": text, "disable_web_page_preview": True}
    if reply.reply_to:
        data["reply_parameters"] = {"message_id": reply.reply_to, "allow_sending_without_reply": True}
    _call(client, token, "sendMessage", data=data)


def run(
    *,
    token: str,
    allowed_chats: Callable[[], set[str]],
    ask: Callable[[str], str],
    state_path: Path = STATE_PATH,
    once: bool = False,
    client: httpx.Client | None = None,
) -> None:
    """Слушать Telegram, пока процесс не остановят. once=True: один getUpdates (для проверки)."""
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(POLL_TIMEOUT + 15, connect=10.0))
    try:
        me = _call(client, token, "getMe", data={})
        bot = BotIdentity(id=int(me["id"]), username=me.get("username", ""))
        log.info("Бот @%s слушает Telegram", bot.username)
        offset = _load_offset(state_path)
        while True:
            try:
                data: dict[str, Any] = {
                    "timeout": 0 if once else POLL_TIMEOUT,
                    "allowed_updates": ["message", "my_chat_member"],
                }
                if offset is not None:
                    data["offset"] = offset
                updates = _call(client, token, "getUpdates", data=data)
            except TelegramError as exc:
                log.warning("getUpdates: %s, пауза 10 с", exc)
                if once:
                    raise
                time.sleep(10)
                continue

            for update in updates or []:
                offset = int(update["update_id"]) + 1
                try:
                    _process(client, token, update, bot, allowed_chats(), ask)
                except Exception:  # одно сообщение не должно ронять бота
                    log.exception("Ошибка при обработке обновления %s", update.get("update_id"))
                _save_offset(state_path, offset)
            if once:
                return
    finally:
        if own:
            client.close()


def _process(client, token, update, bot, allowed, ask) -> None:
    for reply in handle_update(update, bot, allowed):
        if reply.ask is None:
            _send(client, token, reply, reply.text)
            continue
        log.info("Вопрос агенту из чата %s", reply.chat_id)
        try:
            _call(client, token, "sendChatAction", data={"chat_id": reply.chat_id, "action": "typing"})
        except TelegramError:
            pass
        try:
            text = ask(reply.ask)
        except Exception as exc:
            log.exception("Агент не ответил")
            from prime.bot.agent import AgentError

            text = str(exc) if isinstance(exc, AgentError) else "Агент сейчас не может ответить, попробуйте позже."
        _send(client, token, reply, text)
