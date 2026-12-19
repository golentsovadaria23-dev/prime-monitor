"""Факты для расследования: их собирает код, без модели.

Модель сильно сжата и в длинной цепочке запросов может ошибиться, поэтому
главное (какая таблица отклонилась, насколько и с какого часа) считается здесь.
Норма: медиана того же дня недели за прошлые недели, как в проверке 3.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import Any

from prime.db import fetch_all, fetch_one, utc_midnight

NORM_WEEKS = 8
LOOKBACK_DAYS = 14  # насколько далеко назад ищем начало сбоя
CUT_WEEKS = 4
THRESHOLD = 0.3  # отклонение суточного числа строк, с которого источник считаем сбойным
SHARP = 0.6  # час ниже этой доли нормы считается недобором

# источник -> (таблица, что это, колонка времени)
SOURCES = {
    "payments": ("payments", "платежи", "paid_at"),
    "new_subs": ("subscriptions", "оформления подписок", "started_at"),
    "cancels": ("subscriptions", "отмены подписок", "ended_at"),
    "transactions": ("transactions", "покупки у партнёров", "occurred_at"),
    "service_usage": ("service_usage", "сессии в сервисах", "started_at"),
    "support_tickets": ("support_tickets", "обращения в поддержку", "created_at"),
}
METRIC_SOURCE = {"cancels": "cancels", "new_subs": "new_subs", "revenue": "payments", "failed_share": "payments"}

Profile = dict[date, list[int]]  # сутки -> 24 числа


def num(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ")


@dataclass(frozen=True)
class SourceFact:
    """Что стало с одним источником событий в отчётные сутки."""

    source: str
    n: int
    norm: float | None
    onset: datetime | None = None  # первый час отклонения; None: источник в норме

    @property
    def delta(self) -> float | None:
        return None if not self.norm else self.n / self.norm - 1

    @property
    def broken(self) -> bool:
        return self.onset is not None

    def line(self) -> str:
        table, title, column = SOURCES[self.source]
        text = f"{table} ({title}, {column}): {num(self.n)}"
        if self.delta is None:
            return text + ", истории для нормы мало"
        text += f" при обычных {num(self.norm)} ({self.delta * 100:+.0f}%)"
        return text + (f", отклонение с {self.onset:%d.%m.%Y %H:%M} UTC" if self.onset else ", в норме")


def load_profiles(engine: Any, day: date, schema: str) -> dict[str, Profile]:
    start = day - timedelta(days=LOOKBACK_DAYS + 7 * NORM_WEEKS)
    days = [start + timedelta(days=i) for i in range((day - start).days + 1)]
    out: dict[str, Profile] = {s: {d: [0] * 24 for d in days} for s in SOURCES}
    window = {"start": utc_midnight(start), "end": utc_midnight(day + timedelta(days=1))}
    for r in fetch_all(engine, "inv_hourly", window, schema):
        hour = r["hour"].astimezone(UTC)
        out[r["source"]][hour.date()][hour.hour] = int(r["n"])
    return out


def _past(profile: Profile, day: date) -> list[list[int]]:
    """Тот же день недели за прошлые недели, пустые дни не в счёт."""
    past = (profile.get(day - timedelta(days=7 * i)) for i in range(1, NORM_WEEKS + 1))
    found = [p for p in past if p and sum(p) > 0]
    return found if len(found) >= 3 else []


def norm_profile(profile: Profile, day: date) -> list[float] | None:
    past = _past(profile, day)
    return [median(p[h] for p in past) for h in range(24)] if past else None


def day_norm(profile: Profile, day: date) -> float | None:
    past = _past(profile, day)
    return median(sum(p) for p in past) if past else None


def deviation(profile: Profile, day: date) -> float | None:
    norm = day_norm(profile, day)
    return None if not norm or day not in profile else sum(profile[day]) / norm - 1


def onset_hour(today: list[int], usual: list[float], down: bool) -> int:
    """Час, с которого день пошёл не так.

    Вниз: час, от которого до конца суток недобор виден сильнее всего. При плавном угасании
    это час, когда событий стало заметно меньше обычного, а не самое первое снижение.
    Вверх: самый ранний час с превышением не ниже половины пикового.
    """
    if down:
        # граница, после которой недобор против половины обычного уровня наибольший:
        # нормальные часы до обрыва дают минус и в отрезок не попадают
        best, start, short = 0.0, 0, 0.0
        for h in range(23, -1, -1):
            short += SHARP * usual[h] - today[h]
            if short >= best and short > 0:
                best, start = short, h
        return start
    excess = [t - u for t, u in zip(today, usual)]
    peak = max(excess)
    return next(h for h in range(24) if excess[h] >= peak / 2)


def find_onset(profile: Profile, day: date) -> datetime | None:
    """Начало отклонения: идём назад по дням, пока они отклонены в ту же сторону."""
    dev = deviation(profile, day)
    if dev is None or abs(dev) <= THRESHOLD:
        return None
    first = day
    for _ in range(LOOKBACK_DAYS):
        before = deviation(profile, first - timedelta(days=1))
        if before is None or abs(before) <= THRESHOLD or (before < 0) != (dev < 0):
            break
        first -= timedelta(days=1)
    usual = norm_profile(profile, first)
    hour = onset_hour(profile[first], usual, dev < 0) if usual else 0
    return utc_midnight(first) + timedelta(hours=hour)


def source_facts(profiles: dict[str, Profile], day: date) -> list[SourceFact]:
    return [SourceFact(s, sum(p[day]), day_norm(p, day), find_onset(p, day)) for s, p in profiles.items()]


# ---------------------------------------------------------------- тексты для модели


def hourly_text(profiles: dict[str, Profile], facts: list[SourceFact], day: date) -> str:
    lines = []
    for f in facts:
        usual = norm_profile(profiles[f.source], day)
        if not f.broken or usual is None:
            continue
        cells = " ".join(f"{h:02d}:{n}/{u:.0f}" for h, (n, u) in enumerate(zip(profiles[f.source][day], usual)))
        lines.append(f"{f.source}: {cells}")
    return "ПО ЧАСАМ UTC, час:факт/обычно (только отклонившиеся)\n" + "\n".join(lines) if lines else ""


def days_text(profiles: dict[str, Profile], day: date, count: int = 10) -> str:
    lines = ["ПОСЛЕДНИЕ ДНИ, строк за сутки: " + ", ".join(SOURCES)]
    for i in range(count - 1, -1, -1):
        d = day - timedelta(days=i)
        lines.append(f"{d}: " + ", ".join(str(sum(p[d])) for p in profiles.values()))
    return "\n".join(lines)


def _cuts(rows: list[dict], day: date, field: str, title: str) -> str:
    """Разрезы дня против медианы того же дня недели за CUT_WEEKS недель."""
    past_days = {r["day"] for r in rows} - {day}
    table: dict[tuple[str, str], dict[date, float]] = defaultdict(dict)
    for r in rows:
        table[r["cut"], r["value"]][r["day"]] = float(r[field])
    by_cut: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for (cut, value), days in table.items():
        usual = median(days.get(d, 0.0) for d in past_days) if past_days else 0.0
        now = days.get(day, 0.0)
        by_cut[cut].append((abs(now - usual), f"{value} {num(now)}/{num(usual)}"))
    lines = [f"{title}, факт/обычно"]
    lines += [f"- {cut}: " + "; ".join(t for _, t in sorted(v, reverse=True)[:8]) for cut, v in sorted(by_cut.items())]
    return "\n".join(lines)


def cuts_text(engine: Any, day: date, schema: str, sources: set[str]) -> str:
    params = {"days": [day - timedelta(days=7 * i) for i in range(CUT_WEEKS + 1)]}
    parts = []
    if "payments" in sources:
        rows = fetch_all(engine, "inv_payments_cuts", params, schema)
        parts += [_cuts(rows, day, "n_success", "УСПЕШНЫЕ ПЛАТЕЖИ"),
                  _cuts(rows, day, "n_failed", "НЕУСПЕШНЫЕ ПЛАТЕЖИ"),
                  _cuts(rows, day, "revenue", "ВЫРУЧКА, ₽")]
    if sources & {"new_subs", "cancels"}:
        rows = fetch_all(engine, "inv_subs_cuts", params, schema)
        for kind, title in (("cancels", "ОТМЕНЫ"), ("new_subs", "ОФОРМЛЕНИЯ")):
            if kind in sources:
                parts.append(_cuts([r for r in rows if r["kind"] == kind], day, "n", title))
    return "\n\n".join(parts)


def values_text(engine: Any, day: date, schema: str) -> str:
    """Недопустимые значения, дубли и битые связи за сутки (запросы проверок 4, 8, 9)."""
    window = {"start": utc_midnight(day), "end": utc_midnight(day + timedelta(days=1))}
    found: dict[str, Any] = {}
    for name in ("check_values", "check_duplicate_ids", "check_links"):
        found |= fetch_one(engine, name, window, schema)
    return "НЕДОПУСТИМЫЕ ЗНАЧЕНИЯ ЗА СУТКИ: " + ", ".join(f"{k} = {v}" for k, v in found.items())


def monitor_text(store: sqlite3.Connection, report_date: date) -> str:
    """Что известно самому мониторингу: проверки дня и запуски за эту дату."""
    key = (report_date.isoformat(),)
    lines = [f"ПРОВЕРКИ ОТЧЁТА {report_date}"]
    for r in store.execute(
        "select check_id, name, passed, message from check_results where report_date = ? order by check_id", key
    ):
        status = "ok" if r["passed"] else "FAIL"
        lines.append(f"- {r['check_id']} {r['name']}: {status}" + (f", {r['message']}" if r["message"] else ""))
    lines.append("ЗАПУСКИ МОНИТОРИНГА ЗА ЭТУ ДАТУ")
    for r in store.execute(
        "select started_at, status, error from runs where report_date = ? order by id desc limit 5", key
    ):
        lines.append(f"- {r['started_at']}: {r['status']}" + (f", {r['error']}" if r["error"] else ""))
    return "\n".join(lines)
