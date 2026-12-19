"""Ключевая ставка Банка России.

Источник: веб-сервис ЦБ DailyInfo, метод KeyRateXML (SOAP, без ключа).
https://www.cbr.ru/development/DWS/
Сервис отдаёт значение ставки за каждый рабочий день периода. Дату
последнего изменения находим сами: идём назад от даты отчёта, пока
ставка не поменяется.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

from prime.external.http import ExternalError, fetch

URL = "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx"
SOAP_ACTION = '"http://web.cbr.ru/KeyRateXML"'

# Ставка бывает неизменной больше года, поэтому окно берём с запасом
# и при необходимости отодвигаем назад. Ряд ЦБ начинается 13.09.2013.
WINDOW_DAYS = 730
MAX_WINDOWS = 4
SERIES_START = date(2013, 9, 13)

_ENVELOPE = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <KeyRateXML xmlns="http://web.cbr.ru/">
      <fromDate>{start}</fromDate>
      <ToDate>{end}</ToDate>
    </KeyRateXML>
  </soap:Body>
</soap:Envelope>"""


def fetch_key_rates(start: date, end: date, *, timeout: float = 10.0, retries: int = 3) -> dict[date, float]:
    """Ставка по рабочим дням за период [start, end] включительно: {дата: ставка в %}."""
    body = _ENVELOPE.format(start=start.isoformat(), end=end.isoformat()).encode()
    raw = fetch(
        URL,
        data=body,
        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": SOAP_ACTION},
        timeout=timeout,
        retries=retries,
    )
    return parse_key_rates(raw)


def parse_key_rates(raw: bytes) -> dict[date, float]:
    """Разобрать ответ KeyRateXML. Строки вида <KR><DT>2026-08-24T00:00:00+03:00</DT><Rate>14.00</Rate></KR>."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ExternalError(f"ЦБ вернул не XML: {exc}") from exc
    rates: dict[date, float] = {}
    for kr in root.iter():
        if _local(kr.tag) != "KR":
            continue
        fields = {_local(child.tag): (child.text or "").strip() for child in kr}
        try:
            day = datetime.fromisoformat(fields["DT"]).date()
            rates[day] = float(fields["Rate"])
        except (KeyError, ValueError) as exc:
            raise ExternalError(f"ЦБ: не разобрана строка ставки {fields}") from exc
    return rates


def key_rate_on(rates: dict[date, float], day: date) -> tuple[float, date] | None:
    """Ставка на дату day и дата её последнего изменения по уже скачанному ряду.

    Будущее не смотрим: берём только строки с датой не позже day. Если
    ставка не менялась на всём ряду, датой изменения будет начало ряда.
    """
    known = sorted(d for d in rates if d <= day)
    if not known:
        return None
    value = rates[known[-1]]
    changed_on = known[-1]
    for d in reversed(known):
        if rates[d] != value:
            break
        changed_on = d
    return value, changed_on


def get_key_rate(day: date, *, timeout: float = 10.0, retries: int = 3) -> tuple[float, date] | None:
    """Ставка ЦБ, действующая на дату day, и дата её последнего изменения.

    None, если на эту дату ставки ещё не было. При недоступности ЦБ бросает ExternalError.
    """
    end = day
    rates: dict[date, float] = {}
    for _ in range(MAX_WINDOWS):
        start = max(end - timedelta(days=WINDOW_DAYS), SERIES_START)
        rates.update(fetch_key_rates(start, end, timeout=timeout, retries=retries))
        found = key_rate_on(rates, day)
        if found is None:
            return None
        # Если изменение нашлось внутри окна (не на его левом краю), ответ точный.
        if found[1] > min(rates) or start <= SERIES_START:
            return found
        end = start - timedelta(days=1)
    return key_rate_on(rates, day)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
