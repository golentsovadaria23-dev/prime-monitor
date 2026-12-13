"""HTTP-запрос с тайм-аутом и повтором для внешних источников.

Только стандартная библиотека, чтобы внешние источники не тянули новые
зависимости. Повторяем то, что может пройти со второй попытки: обрыв сети,
тайм-аут, ответы 429 и 5xx. Ошибки 4xx не повторяем: запрос неправильный,
и повтор ничего не изменит.
"""

from __future__ import annotations

import logging
import ssl
import time
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

USER_AGENT = "prime-monitor/0.1 (+https://github.com/golentsovadaria23-dev/prime-monitor)"


def _ssl_context() -> ssl.SSLContext:
    """Корневые сертификаты из certifi, если он есть.

    Python с python.org на macOS не видит системных сертификатов, и без
    certifi любой https-запрос падает с CERTIFICATE_VERIFY_FAILED.
    """
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


_SSL = _ssl_context()


class ExternalError(RuntimeError):
    """Внешний источник не ответил или ответил не тем, что ожидали."""


def fetch(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    retries: int = 3,
    backoff: float = 1.0,
) -> bytes:
    """Вернуть тело ответа. После всех неудачных попыток бросить ExternalError.

    retries — сколько всего попыток, паузы между ними растут: backoff, 2·backoff, ...
    """
    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=_SSL) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        log.warning("%s: попытка %d из %d не удалась: %s", _host(url), attempt, retries, last_error)
        if attempt < retries:
            time.sleep(backoff * 2 ** (attempt - 1))
    raise ExternalError(f"{_host(url)} недоступен: {last_error}")


def _host(url: str) -> str:
    return urllib.request.urlparse(url).netloc or url
