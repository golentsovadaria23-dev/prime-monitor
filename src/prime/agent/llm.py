"""Вызов локальной модели и цикл «модель просит инструмент, код его выполняет».

Два способа обращения, выбирает LLM_NUM_CTX в .env:

* LLM_NUM_CTX задан: родной API Ollama (POST /api/chat). Только в нём можно
  передать размер контекста. По умолчанию Ollama открыла нашу модель
  с контекстом 4096 токенов (замер 19.12.2026), описание базы туда не влезает,
  а лишнее Ollama отбрасывает молча.
* LLM_NUM_CTX пуст: OpenAI-совместимый POST {base_url}/chat/completions
  (llama.cpp, LM Studio, vLLM). Контекст тогда задаётся на стороне сервера.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(600.0, connect=10.0)  # первая загрузка модели в память занимает до полуминуты
MAX_STEPS = 10  # сколько раз модель может обратиться к инструментам за одну задачу
MAX_TOKENS = 6000  # потолок одного ответа вместе с рассуждениями: модель не зациклится
_THINK = re.compile(r"<think>.*?(</think>|$)", re.DOTALL)

FINISH = (
    "Инструменты больше недоступны. Сформулируй итоговый ответ по тому, что уже известно. "
    "Если данных не хватило, так и скажи."
)


class AgentError(RuntimeError):
    """Агент не смог ответить. Текст безопасен для чата."""


class BrokenCall(AgentError):
    """Рантайм не смог разобрать вызов инструмента, который написала модель."""


@dataclass(frozen=True)
class LLMSettings:
    """Где живёт локальная модель. Значения из .env (settings.load_secrets)."""

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = field(repr=False, default=None)
    num_ctx: int | None = None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    def require(self) -> None:
        if not self.configured:
            raise AgentError("Агент не настроен: в .env нужны LLM_BASE_URL и LLM_MODEL")


class Tools(Protocol):
    specs: list[dict]

    def run(self, name: str, args: Any) -> str: ...


def chat(client: httpx.Client, llm: LLMSettings, messages: list[dict], tools: list[dict], *, think: bool = True) -> dict:
    """Один запрос к модели. Возвращает сообщение assistant."""
    headers = {"Authorization": f"Bearer {llm.api_key}"} if llm.api_key else {}
    base = llm.base_url.rstrip("/")
    body: dict[str, Any] = {"model": llm.model, "messages": messages, "stream": False}
    if tools:
        body["tools"] = tools
    if llm.num_ctx:
        url = base.removesuffix("/v1") + "/api/chat"
        body |= {
            "think": think,
            "keep_alive": "30m",
            "options": {"num_ctx": llm.num_ctx, "temperature": 0.1, "num_predict": MAX_TOKENS},
        }
    else:
        url = base + "/chat/completions"
        body |= {"temperature": 0.1, "max_tokens": MAX_TOKENS}
    try:
        resp = client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise AgentError(f"Локальная модель недоступна ({type(exc).__name__}): проверьте, что рантайм запущен") from exc
    if resp.status_code == 500 and "invalid tool call" in resp.text:
        raise BrokenCall("Модель не дописала вызов инструмента")
    if resp.status_code != 200:
        raise AgentError(f"Локальная модель ответила ошибкой HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
        return data["message"] if llm.num_ctx else data["choices"][0]["message"]
    except (ValueError, KeyError, IndexError) as exc:
        raise AgentError("Локальная модель вернула ответ в неожиданном формате") from exc


def _table_row(m: re.Match) -> str:
    first, *rest = (c.strip() for c in m.group(1).split("|"))
    return f"• {first}: {', '.join(rest)}" if rest else f"• {first}"


def plain(text: str) -> str:
    """Текст для Telegram: без рассуждений и Markdown-разметки, которую чат не покажет."""
    text = _THINK.sub("", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.DOTALL)
    # таблицу Markdown чат показывает палками: строки превращаем в список
    text = re.sub(r"^\|.*\|[ \t]*\n\|[ :|-]+\|[ \t]*\n", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\|(.+)\|[ \t]*$", _table_row, text, flags=re.MULTILINE)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^(\s*)[*-]\s+", r"\1• ", text, flags=re.MULTILINE)
    return text.replace("`", "").strip()


def shorten(text: str, limit: int) -> str:
    """Обрезать по границе строки, чтобы ответ поместился в одно сообщение."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    return (cut.rsplit("\n", 1)[0] if "\n" in cut[limit // 2:] else cut).rstrip() + "…"


def run_loop(
    messages: list[dict],
    tools: Tools,
    llm: LLMSettings,
    *,
    client: httpx.Client | None = None,
    max_steps: int = MAX_STEPS,
    on_step: Callable[[str], None] | None = None,
    think: bool = True,
) -> str:
    """Довести задачу до текстового ответа. messages дополняется по ходу работы."""
    llm.require()
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        for step in range(1, max_steps + 1):
            t0 = time.monotonic()
            try:
                msg = chat(client, llm, messages, tools.specs, think=think)
            except BrokenCall as exc:
                # ответ упёрся в MAX_TOKENS посреди вызова: короче получается без рассуждений
                log.warning("Агент: шаг %d, %.0f с: %s", step, time.monotonic() - t0, exc)
                if not think:
                    raise
                think = False
                continue
            calls = msg.get("tool_calls") or []
            log.info("Агент: шаг %d, %.0f с, вызовов инструментов %d", step, time.monotonic() - t0, len(calls))
            if not calls:
                text = plain(msg.get("content") or "")
                if text:
                    return text
                if not think:
                    break
                # модель упёрлась в MAX_TOKENS, рассуждая по кругу: дальше работаем без рассуждений
                log.info("Агент: рассуждения не закончились ни ответом, ни запросом, продолжаю без них")
                think = False
                continue
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}
                            | ({"thinking": msg["thinking"]} if msg.get("thinking") else {}))
            for call in calls:
                fn = call.get("function") or {}
                name = fn.get("name", "")
                if on_step:
                    on_step(name)
                result = tools.run(name, fn.get("arguments"))
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "name": name, "tool_name": name, "content": result})
        messages.append({"role": "user", "content": FINISH})
        text = plain(chat(client, llm, messages, [], think=False).get("content") or "")
        if not text:
            raise AgentError("Модель не смогла сформулировать ответ, попробуйте переформулировать вопрос.")
        return text
    finally:
        if own:
            client.close()


def parse_args(raw: Any) -> dict | None:
    """Аргументы вызова: в OpenAI-формате это строка JSON, у Ollama сразу словарь."""
    try:
        args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except (ValueError, TypeError):
        return None
    return args if isinstance(args, dict) else None
