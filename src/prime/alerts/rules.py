"""Правила аномалий: сравнение дня с нормой того же дня недели.

Норма для метрики в отчёте за дату D:

    медиана значений той же метрики в отчётах D-7, D-14, D-21, D-28
    (тот же день недели за 4 предыдущие недели) и MAD, типичное
    отклонение от этой медианы: медиана |x - медиана|.

День тревожный, если значение выше медиана + k * MAD (для метрик, где
плохо «больше») или ниже медиана - k * MAD (где плохо «меньше»).

Почему так, а не «отмен больше, чем новых»: отмены обгоняют новые
подписки и в обычные дни, правило давало бы ложные тревоги. Медиана и MAD
не ломаются от одного выброса в истории: всплеск 22-23 августа не
поднимет норму следующих недель так, как поднял бы среднее.

Правила не ходят в ПРАЙМ: история берётся из data/prime.db через
`history` (это storage.metric_history), значение дня из result.metrics.
Если проверки дня 1-3 не прошли, правила не запускаются вовсе. Если
проверка 4-9 пометила метрику недостоверной, правило по ней молчит.

Кроме аномалий evaluate записывает в result.rules_checked ключи правил,
которые в этот день действительно сравнили с нормой. Правило, пропущенное
из-за недостоверной метрики, пустого значения, короткой истории или
выключенное, туда не попадает, и его открытый инцидент не закрывается:
«не проверяли» не значит «вернулось в норму».

Все пороги и k приходят аргументом `params` (раздел [alerts] config.toml):

    k                  множитель MAD для всех правил, по умолчанию 3
    k_by_rule          словарь {ключ правила: k}, если правилу нужен свой k
    weeks              сколько недель брать для нормы, по умолчанию 4
    min_points         меньше точек истории: правило молчит, по умолчанию 3
    mad_floor_share    нижняя граница MAD в долях медианы, по умолчанию 0.05
    channel_almost_all порог «почти все через ...», по умолчанию 0.9
    channel_mostly     порог «в основном через ...», по умолчанию 0.5
    disabled           список ключей правил, которые выключены

Нижняя граница MAD нужна, когда четыре недели почти одинаковы: MAD
тогда близок к нулю, и тревогу давало бы любое шевеление.

k подбирается функцией tune_k по истории (см. notebooks/alerts_k_tuning.py).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Any, Literal

from prime.types import Anomaly, DayResult, MetricValue

log = logging.getLogger(__name__)

Direction = Literal["up", "down"]
History = Callable[..., list[tuple[date, float | None]]]

WEEKDAY_PLURAL = (
    "по понедельникам",
    "по вторникам",
    "по средам",
    "по четвергам",
    "по пятницам",
    "по субботам",
    "по воскресеньям",
)

NO_CHANNEL = "без канала"

DEFAULTS: dict[str, Any] = {
    "k": 3.0,
    "weeks": 4,
    "min_points": 3,
    "mad_floor_share": 0.05,
    "channel_almost_all": 0.9,
    "channel_mostly": 0.5,
}


# ---------------------------------------------------------------- норма


@dataclass(frozen=True)
class Norm:
    """Норма метрики: медиана, MAD (с нижней границей) и порог тревоги."""

    median: float
    mad: float
    k: float
    direction: Direction
    points: int

    @property
    def threshold(self) -> float:
        if self.direction == "up":
            return self.median + self.k * self.mad
        return self.median - self.k * self.mad

    def is_anomalous(self, value: float) -> bool:
        if self.direction == "up":
            return value > self.threshold
        return value < self.threshold


def mad(values: Iterable[float]) -> float:
    """Медианное абсолютное отклонение от медианы."""
    xs = list(values)
    m = median(xs)
    return median(abs(x - m) for x in xs)


def make_norm(
    values: Iterable[float],
    *,
    k: float,
    direction: Direction,
    min_points: int = 3,
    mad_floor_share: float = 0.05,
) -> Norm | None:
    """Норма по значениям истории или None, если истории мало."""
    xs = [float(v) for v in values if v is not None]
    if len(xs) < min_points:
        return None
    m = median(xs)
    spread = max(mad(xs), mad_floor_share * abs(m))
    return Norm(median=m, mad=spread, k=k, direction=direction, points=len(xs))


def same_weekday_values(
    history: History,
    name: str,
    report_date: date,
    *,
    weeks: int,
    window: str = "day",
    dims: dict[str, str] | None = None,
) -> list[float]:
    """Значения метрики в отчётах D-7, D-14, ... D-7*weeks (тот же день недели)."""
    wanted = {report_date - timedelta(days=7 * i) for i in range(1, weeks + 1)}
    rows = history(name, report_date, 7 * weeks, window=window, dims=dims)
    return [float(v) for d, v in rows if d in wanted and v is not None]


# ---------------------------------------------------------------- правила


@dataclass(frozen=True)
class Rule:
    """Правило «метрика дня против нормы того же дня недели»."""

    key: str
    metric: str
    direction: Direction
    title: str  # как метрика называется в сводке
    unit: Literal["count", "rub", "share"] = "count"
    with_channel: bool = False  # дописать главный канал (для отмен)


RULES: tuple[Rule, ...] = (
    Rule("cancels_above_norm", "cancels", "up", "Отмены", "count", with_channel=True),
    Rule("failed_share_above_norm", "failed_share", "up", "Доля неуспешных платежей", "share"),
    Rule("revenue_below_norm", "revenue", "down", "Выручка", "rub"),
    Rule("new_subs_below_norm", "new_subs", "down", "Новые подписки", "count"),
)


def evaluate(result: DayResult, *, history: History, params: Mapping[str, Any]) -> list[Anomaly]:
    """Этап «Правила»: аномалии дня по всем включённым правилам.

    Побочно записывает в result.rules_checked ключи правил, которые сравнили с нормой,
    а в result.rules_no_history метрики правил, для нормы которых мало истории.
    """
    result.rules_checked = frozenset()
    result.rules_no_history = ()
    if not result.day_trusted:
        return []
    p = {**DEFAULTS, **dict(params or {})}
    disabled = set(p.get("disabled") or ())
    k_by_rule = dict(p.get("k_by_rule") or {})
    untrusted = _untrusted_metrics(result)

    anomalies: list[Anomaly] = []
    checked: set[str] = set()
    no_history: list[str] = []
    for rule in RULES:
        if rule.key in disabled:
            continue
        if rule.metric in untrusted:
            log.info("Правило %s пропущено: метрика %s недостоверна", rule.key, rule.metric)
            continue
        value = day_value(result.metrics, rule.metric)
        if value is None:
            log.info("Правило %s пропущено: нет значения %s за день", rule.key, rule.metric)
            continue
        norm = make_norm(
            same_weekday_values(history, rule.metric, result.report_date, weeks=int(p["weeks"])),
            k=float(k_by_rule.get(rule.key, p["k"])),
            direction=rule.direction,
            min_points=int(p["min_points"]),
            mad_floor_share=float(p["mad_floor_share"]),
        )
        if norm is None:
            log.info("Правило %s пропущено: мало истории для нормы", rule.key)
            no_history.append(rule.metric)
            continue
        checked.add(rule.key)
        if not norm.is_anomalous(value):
            continue

        details: dict[str, Any] = {
            "median": norm.median,
            "mad": norm.mad,
            "k": norm.k,
            "threshold": norm.threshold,
            "points": norm.points,
            "weekday": result.data_day.weekday(),
        }
        channel_text = ""
        if rule.with_channel:
            by_channel = channel_values(result.metrics, rule.metric)
            channel_text = describe_channel(
                by_channel, almost_all=float(p["channel_almost_all"]), mostly=float(p["channel_mostly"])
            )
            details["by_channel"] = by_channel
        anomalies.append(
            Anomaly(
                key=rule.key,
                metric=rule.metric,
                value=value,
                norm=norm.median,
                message=format_message(rule, value, norm, result.data_day, channel_text),
                details=details,
            )
        )
    result.rules_checked = frozenset(checked)
    result.rules_no_history = tuple(no_history)
    return anomalies


def _untrusted_metrics(result: DayResult) -> set[str]:
    return {m for c in result.checks if not c.passed for m in c.metrics}


def day_value(metrics: Iterable[MetricValue], name: str) -> float | None:
    """Итог метрики за день: строка без разреза, иначе сумма по каналам."""
    rows = [m for m in metrics if m.name == name and m.window == "day"]
    for m in rows:
        if not m.dims:
            return None if m.value is None else float(m.value)
    by_channel = [m.value for m in rows if set(m.dims) == {"channel"} and m.value is not None]
    return float(sum(by_channel)) if by_channel else None


def channel_values(metrics: Iterable[MetricValue], name: str) -> dict[str, float]:
    """Значения метрики за день по каналам. Пустой канал считается «без канала»."""
    out: dict[str, float] = {}
    for m in metrics:
        if m.name == name and m.window == "day" and set(m.dims) == {"channel"} and m.value is not None:
            ch = (m.dims["channel"] or "").strip() or NO_CHANNEL
            out[ch] = out.get(ch, 0.0) + float(m.value)
    return out


# ---------------------------------------------------------------- тексты


def describe_channel(by_channel: Mapping[str, float], *, almost_all: float, mostly: float) -> str:
    """«почти все через X» от almost_all, «в основном через X» от mostly, иначе «распределены»."""
    total = sum(by_channel.values())
    if total <= 0:
        return ""
    top, top_value = max(by_channel.items(), key=lambda kv: kv[1])
    share = top_value / total
    via = "без канала" if top == NO_CHANNEL else f"через {top}"
    if share >= almost_all:
        return f"почти все {via}"
    if share >= mostly:
        return f"в основном {via}"
    return "распределены по каналам"


def fmt_number(x: float, unit: str) -> str:
    if unit == "share":
        return f"{x * 100:.1f}%".replace(".", ",")
    s = f"{round(x):,}".replace(",", " ")
    return f"{s} ₽" if unit == "rub" else s


def format_message(rule: Rule, value: float, norm: Norm, data_day: date, channel_text: str = "") -> str:
    """Строка для сводки, например:
    «Отмены: 14 120 ⚠️ — обычно ~250 по воскресеньям (×56), почти все через partner_telecom»
    """
    usual = f"обычно ~{fmt_number(norm.median, rule.unit)} {WEEKDAY_PLURAL[data_day.weekday()]}"
    if norm.median > 0:
        if rule.direction == "up":
            ratio = value / norm.median
            usual += f" (×{ratio:.0f})" if ratio >= 10 else f" (×{ratio:.1f})".replace(".", ",")
        else:
            usual += f" ({(value / norm.median - 1) * 100:+.0f}%)".replace("-", "−")
    text = f"{rule.title}: {fmt_number(value, rule.unit)} ⚠️ — {usual}"
    return f"{text}, {channel_text}" if channel_text else text


# ---------------------------------------------------------------- подбор k


@dataclass(frozen=True)
class TuneRow:
    k: float
    alarms: list[date]  # тревоги в обычные дни (известные события исключены)
    events_caught: list[date]  # какие из известных событий правило поймало


def alarm_days(
    series: Mapping[date, float],
    *,
    k: float,
    direction: Direction,
    weeks: int = 4,
    min_points: int = 3,
    mad_floor_share: float = 0.05,
) -> list[date]:
    """Дни, в которые правило сработало бы при данном k.

    series: {дата отчёта: значение метрики}. Норма считается так же, как в
    evaluate: по тем же дням недели за предыдущие weeks недель, без будущего.
    """
    out = []
    for d in sorted(series):
        hist = [series[d - timedelta(days=7 * i)] for i in range(1, weeks + 1)
                if (d - timedelta(days=7 * i)) in series]
        norm = make_norm(hist, k=k, direction=direction, min_points=min_points, mad_floor_share=mad_floor_share)
        if norm is not None and series[d] is not None and norm.is_anomalous(series[d]):
            out.append(d)
    return out


def tune_k(
    series: Mapping[date, float],
    *,
    direction: Direction,
    events: Iterable[date] = (),
    ignore: Iterable[date] = (),
    since: date | None = None,
    ks: Iterable[float] = (2, 2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 6.5, 7, 7.5, 8, 9, 10),
    max_alarms: int = 0,
    **norm_kwargs: Any,
) -> tuple[float | None, list[TuneRow]]:
    """Наименьший k, при котором обычные дни дают не больше max_alarms тревог
    и при этом все известные события (events) ловятся.

    ignore: дни, которые не считаются ни обычными, ни событием (например,
    недогруженный день, который отсеет проверка 2). since: считать тревоги
    только с этой даты (раньше история короче, чем в мониторинге).
    Возвращает (k или None, таблицу по всем k), чтобы выбор было видно.
    """
    events = set(events)
    skip = set(ignore)
    table = []
    chosen = None
    for k in sorted(ks):
        days = [d for d in alarm_days(series, k=k, direction=direction, **norm_kwargs)
                if d not in skip and (since is None or d >= since)]
        row = TuneRow(k=k, alarms=[d for d in days if d not in events],
                      events_caught=[d for d in days if d in events])
        table.append(row)
        if chosen is None and len(row.alarms) <= max_alarms and set(row.events_caught) == events:
            chosen = k
    return chosen, table
