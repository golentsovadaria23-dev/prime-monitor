"""Журнал в logs/prime.log без секретов.

Вызывается один раз из cli.py: setup_logging(log_dir, level). Остальные
модули берут журнал как обычно: log = logging.getLogger(__name__).
Пароли из строк подключения и токены Telegram вырезаются фильтром
до записи в файл, даже если попали в текст исключения.
"""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_PATTERNS = [
    # postgresql+psycopg://user:password@host -> postgresql+psycopg://user:***@host
    (re.compile(r"(\w[\w+.-]*://[^:/@\s]+:)[^@\s]+(@)"), r"\1***\2"),
    # https://api.telegram.org/bot123456:ABC.../sendMessage
    (re.compile(r"(/bot)\d+:[\w-]+"), r"\1***"),
    # голый токен бота 123456789:AA...
    (re.compile(r"\b\d{6,}:[\w-]{30,}\b"), "***"),
    # password=..., token=..., api_key=...
    (re.compile(r"(?i)\b(password|passwd|token|api_key|apikey|secret)=([^\s&]+)"), r"\1=***"),
]


def mask_secrets(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class SecretFilter(logging.Filter):
    """Подменяет секреты в готовом тексте записи, включая traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.msg = mask_secrets(message)
        record.args = None
        if record.exc_text:
            record.exc_text = mask_secrets(record.exc_text)
        return True


def setup_logging(log_dir: Path | str = "logs", level: str = "INFO", console: bool = True) -> Path:
    """Настроить корневой журнал: файл с ротацией и, по желанию, консоль (stderr).

    Возвращает путь к файлу журнала.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "prime.log"

    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    secret_filter = SecretFilter()
    file_handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(FORMAT))
    file_handler.addFilter(secret_filter)
    root.addHandler(file_handler)

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        stream.addFilter(secret_filter)
        root.addHandler(stream)

    # Сторонние библиотеки пишут в журнал URL запросов, а в URL Telegram
    # есть токен. Оставляем от них только предупреждения.
    for noisy in ("urllib3", "requests", "httpx", "httpcore", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return path
