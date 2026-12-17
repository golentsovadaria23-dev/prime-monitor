"""Отправка в Telegram: sendMessage и sendPhoto через Bot API.

Главная функция этапа: send_report(report, *, token, chat_id), chat_id: один чат или список.

* Report.text делится на отдельные сообщения по report.MESSAGE_SEPARATOR:
  сводка, предупреждение о данных и каждый новый алёрт уходят отдельно.
  Каскад (Report.chart_png) уходит сразу после сводки.
* Сообщение длиннее 4096 символов делится по строкам.
* Без дублей при повторном запуске: всё, что ушло, записывается в журнал
  data/telegram_sent.jsonl (отпечаток чата и содержимого). Если тот же день
  перезапустили, уже отправленные части пропускаются, а недошедшие
  после сбоя досылаются.
* Тайм-аут на каждый запрос, повтор при сетевой ошибке, 5xx и 429.
* Токен живёт только в .env и в URL запроса; в журнал и в тексты ошибок
  он не попадает.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import httpx

from prime.report import TELEGRAM_LIMIT, split_messages
from prime.types import Report

log = logging.getLogger(__name__)

API = "https://api.telegram.org"
DEFAULT_JOURNAL = Path("data/telegram_sent.jsonl")
TIMEOUT = httpx.Timeout(15.0, connect=5.0)
ATTEMPTS = 3
CAPTION = "Каскад: из чего сложилось изменение выручки за 7 дней"


class TelegramError(RuntimeError):
    """Ошибка отправки. Текст никогда не содержит токен."""


# ---------------------------------------------------------------- журнал отправленного


class SentJournal:
    """Отпечатки отправленных сообщений, по одному JSON на строку."""

    def __init__(self, path: Path | str | None):
        self.path = Path(path) if path else None
        self._seen: set[str] = set()
        if self.path and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    self._seen.add(json.loads(line)["key"])
                except (ValueError, KeyError):
                    continue

    @staticmethod
    def key(chat_id: str, kind: str, payload: bytes | str) -> str:
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        h = hashlib.sha256()
        for part in (str(chat_id).encode(), kind.encode(), payload):
            h.update(part)
            h.update(b"\0")
        return h.hexdigest()

    def __contains__(self, key: str) -> bool:
        return key in self._seen

    def add(self, key: str, preview: str) -> None:
        self._seen.add(key)
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row = {"key": key, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "preview": preview[:80]}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- Bot API


def _call(client: httpx.Client, token: str, method: str, *, data: dict, files: dict | None = None) -> dict:
    """Один вызов Bot API с повторами. Возвращает поле result ответа."""
    url = f"{API}/bot{token}/{method}"
    last = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            if files:
                resp = client.post(url, data=data, files=files)
            else:
                resp = client.post(url, json=data)
        except httpx.HTTPError as exc:
            # str(exc) у httpx может содержать URL с токеном: берём только тип.
            last = f"сетевая ошибка {type(exc).__name__}"
            log.warning("Telegram %s: %s, попытка %d из %d", method, last, attempt, ATTEMPTS)
            time.sleep(2 ** (attempt - 1))
            continue

        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 200 and body.get("ok"):
            return body.get("result", {})

        description = str(body.get("description", ""))[:200]
        last = f"HTTP {resp.status_code} {description}".strip()
        if resp.status_code == 429 or resp.status_code >= 500:
            wait = (body.get("parameters") or {}).get("retry_after") or 2 ** (attempt - 1)
            log.warning("Telegram %s: %s, повтор через %s с", method, last, wait)
            time.sleep(min(float(wait), 30.0))
            continue
        break  # 400, 401, 403: повтор не поможет
    raise TelegramError(f"Telegram {method} не удался: {last}")


def split_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Разбить длинный текст на части не длиннее limit, по возможности по строкам."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # одна строка длиннее лимита
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def send_message(token: str, chat_id: str, text: str, *, client: httpx.Client | None = None) -> None:
    """Отправить один текст (длинный делится на части). Без журнала дублей:
    для разовых уведомлений, например о сбое запуска."""
    with _client(client) as c:
        for part in split_text(text):
            _call(c, token, "sendMessage", data={"chat_id": chat_id, "text": part,
                                                 "disable_web_page_preview": True})


def send_photo(token: str, chat_id: str, png: bytes, caption: str = "", *, client: httpx.Client | None = None) -> None:
    with _client(client) as c:
        _call(c, token, "sendPhoto", data={"chat_id": chat_id, "caption": caption[:1024]},
              files={"photo": ("chart.png", png, "image/png")})


class _client:
    """Контекст: свой httpx.Client или переданный снаружи (в тестах)."""

    def __init__(self, client: httpx.Client | None):
        self._own = client is None
        self._client = client or httpx.Client(timeout=TIMEOUT)

    def __enter__(self) -> httpx.Client:
        return self._client

    def __exit__(self, *exc) -> None:
        if self._own:
            self._client.close()


# ---------------------------------------------------------------- этап


def send_report(
    report: Report,
    *,
    token: str,
    chat_id: str | Sequence[str],
    journal: Path | str | None = DEFAULT_JOURNAL,
    client: httpx.Client | None = None,
) -> int:
    """Отправить сводку, картинку каскада, предупреждения и алёрты в каждый чат.

    chat_id: один чат или список. Сбой в одном чате не мешает остальным:
    все чаты обходятся, а в конце поднимается TelegramError со списком
    неудачных. При повторном запуске уже доставленное пропускается по журналу,
    так что досылается только недошедшее.

    Возвращает число реально отправленных сообщений по всем чатам (пропущенные
    как уже отправленные не считаются). journal=None отключает защиту от дублей.
    """
    chats = [chat_id] if isinstance(chat_id, str) else list(chat_id)
    chats = [str(c).strip() for c in chats if str(c).strip()]
    if not token or not chats:
        raise TelegramError("Нужны токен бота (TELEGRAM_BOT_TOKEN) и хотя бы один chat_id (TELEGRAM_CHAT_IDS в .env)")
    sent_log = SentJournal(journal)
    messages = split_messages(report.text)

    # порядок: сводка, каскад, остальные сообщения
    items: list[tuple[str, str | bytes]] = []
    if messages:
        items.append(("text", messages[0]))
    if report.chart_png:
        items.append(("photo", report.chart_png))
    items += [("text", m) for m in messages[1:]]

    sent = 0
    failed: list[str] = []
    with _client(client) as c:
        for chat in chats:
            try:
                sent += _send_items(c, token, chat, items, sent_log)
            except TelegramError as exc:
                log.error("Telegram: чат %s: %s", chat, exc)
                failed.append(f"{chat}: {exc}")
    log.info("Telegram: чатов %d, отправлено сообщений %d", len(chats), sent)
    if failed:
        raise TelegramError(f"Сводка не дошла до {len(failed)} из {len(chats)} чатов: " + "; ".join(failed))
    return sent


def _send_items(c: httpx.Client, token: str, chat: str, items, sent_log: SentJournal) -> int:
    sent = 0
    for kind, payload in items:
        key = SentJournal.key(chat, kind, payload)
        if key in sent_log:
            log.info("Telegram %s: %s уже отправлялось, пропускаю", chat, "картинка" if kind == "photo" else "сообщение")
            continue
        if kind == "photo":
            send_photo(token, chat, payload, CAPTION, client=c)
            preview = "[каскад]"
        else:
            send_message(token, chat, payload, client=c)
            preview = payload.split("\n", 1)[0]
        sent_log.add(key, preview)
        sent += 1
    return sent
