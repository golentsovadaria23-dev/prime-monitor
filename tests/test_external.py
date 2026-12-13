"""Тесты внешних источников без сети: ответы ЦБ и isdayoff подменяются.

Проверка на живых источниках: PRIME_LIVE=1 uv run pytest tests/test_external.py
"""

from __future__ import annotations

import io
import os
import urllib.error
from datetime import date

import pytest

import prime.external as ext
from prime.external import calendar, cbr, http
from prime.external.http import ExternalError


def _cbr_xml(rows: list[tuple[str, str]]) -> bytes:
    krs = "".join(f"<KR><DT>{d}T00:00:00+03:00</DT><Rate>{r}</Rate></KR>" for d, r in rows)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        '<KeyRateXMLResponse xmlns="http://web.cbr.ru/"><KeyRateXMLResult>'
        f'<KeyRate xmlns="">{krs}</KeyRate>'
        "</KeyRateXMLResult></KeyRateXMLResponse></soap:Body></soap:Envelope>"
    ).encode()


# ---------------------------------------------------------------- ЦБ


def test_parse_key_rates():
    raw = _cbr_xml([("2026-08-24", "14.00"), ("2026-08-21", "14.50")])
    assert cbr.parse_key_rates(raw) == {date(2026, 8, 24): 14.0, date(2026, 8, 21): 14.5}


def test_parse_key_rates_rejects_garbage():
    with pytest.raises(ExternalError):
        cbr.parse_key_rates(b"<html>503</html")


def test_key_rate_on_finds_last_change_and_ignores_future():
    rates = {
        date(2026, 7, 24): 16.0,
        date(2026, 7, 27): 14.0,  # изменение
        date(2026, 7, 28): 14.0,
        date(2026, 8, 21): 14.0,
        date(2026, 8, 24): 13.0,  # будущее для отчёта за 23.08
    }
    assert cbr.key_rate_on(rates, date(2026, 8, 23)) == (14.0, date(2026, 7, 27))
    assert cbr.key_rate_on(rates, date(2026, 7, 1)) is None


def test_get_key_rate_extends_window_when_no_change_inside(monkeypatch):
    calls = []

    def fake_fetch(start, end, **kw):
        calls.append((start, end))
        if len(calls) == 1:  # всё окно с одной ставкой: изменение раньше
            return {start: 21.0, end: 21.0}
        return {start: 16.0, date(2024, 1, 10): 21.0, end: 21.0}

    monkeypatch.setattr(cbr, "fetch_key_rates", fake_fetch)
    assert cbr.get_key_rate(date(2026, 8, 24)) == (21.0, date(2024, 1, 10))
    assert len(calls) == 2


# ---------------------------------------------------------------- календарь


def test_parse_day_codes_march_2026():
    # 01.03 вс, 02-06 будни, 07 сб, 08 праздник, 09 перенос выходного, 10 рабочий
    codes = calendar.parse_day_codes("1000001810", date(2026, 3, 1), date(2026, 3, 10))
    types = {d: calendar.DAY_TYPES[c] for d, c in codes.items()}
    assert types[date(2026, 3, 8)] == "праздник"
    assert types[date(2026, 3, 9)] == "выходной"
    assert types[date(2026, 3, 10)] == "рабочий"


@pytest.mark.parametrize("raw", ["101", "199", "100", "1x"])
def test_parse_day_codes_rejects_errors(raw):
    with pytest.raises(ExternalError):
        calendar.parse_day_codes(raw, date(2026, 3, 1), date(2026, 3, 2))


def test_preholiday_day_is_working():
    assert calendar.DAY_TYPES["2"] == "рабочий"


# ---------------------------------------------------------------- повтор и тайм-аут


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_retries_then_succeeds(monkeypatch):
    attempts = []

    def fake_urlopen(req, timeout, context=None):
        attempts.append(timeout)
        if len(attempts) < 3:
            raise TimeoutError("timed out")
        return _Resp(b"ok")

    monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    assert http.fetch("https://example.org", timeout=5, retries=3) == b"ok"
    assert attempts == [5, 5, 5]


def test_fetch_does_not_retry_client_error(monkeypatch):
    attempts = []

    def fake_urlopen(req, timeout, context=None):
        attempts.append(1)
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    with pytest.raises(ExternalError):
        http.fetch("https://example.org", retries=3)
    assert len(attempts) == 1


# ---------------------------------------------------------------- общие функции


def test_unavailable_source_returns_none_and_logs(monkeypatch, caplog):
    def down(*a, **kw):
        raise ExternalError("cbr.ru недоступен")

    monkeypatch.setattr(ext._cbr, "get_key_rate", down)
    monkeypatch.setattr(ext._calendar, "get_day_type", down)
    assert ext.get_key_rate(date(2026, 8, 24)) is None
    assert ext.get_day_type(date(2026, 8, 23)) is None
    assert "не получен" in caplog.text


def test_get_key_rate_returns_keyrate(monkeypatch):
    monkeypatch.setattr(ext._cbr, "get_key_rate", lambda d, **kw: (14.0, date(2026, 7, 27)))
    rate = ext.get_key_rate(date(2026, 8, 24))
    assert rate.value == 14.0 and rate.changed_on == date(2026, 7, 27)


# ---------------------------------------------------------------- живые источники


live = pytest.mark.skipif(os.environ.get("PRIME_LIVE") != "1", reason="нужна сеть: PRIME_LIVE=1")


@live
def test_live_day_types():
    assert ext.get_day_type(date(2026, 3, 8)) == "праздник"
    assert ext.get_day_type(date(2026, 3, 9)) == "выходной"
    assert ext.get_day_type(date(2026, 8, 24)) == "рабочий"


@live
def test_live_key_rate():
    rate = ext.get_key_rate(date(2026, 8, 24))
    assert rate is not None and rate.value > 0 and rate.changed_on <= date(2026, 8, 24)
