"""Сводка за день: текст для телефона и каскадная диаграмма факторного анализа.

Главная функция этапа: build_report(result, *, params) -> Report.

Report.text состоит из нескольких сообщений, разделённых строкой
MESSAGE_SEPARATOR:

  1. сводка (первая строка: дата, вторая: тип дня и ставка ЦБ);
  2. предупреждение о данных, если какая-то проверка не прошла;
  3. короткая заметка, если у проверки статус warning;
  4. по одному сообщению на каждый новый инцидент.

В консоли и в файле разделитель виден как черта между сообщениями,
а notify/telegram.py по нему делит текст и отправляет части отдельно.
Каскад лежит в Report.chart_png и уходит сразу после сводки.

Доли (failed_share, churn_7d, recovered_3d_share) ожидаются в долях
единицы: 0.042 означает 4,2%.

Параметры из раздела [report] config.toml (все необязательные):
  chart = true            рисовать ли каскад
  max_length = 4096       предел длины одного сообщения Telegram
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from prime.quality import bad_days
from prime.types import (
    PAYERS,
    Anomaly,
    CheckResult,
    DayResult,
    FactorResult,
    Incident,
    MetricValue,
    Report,
)

log = logging.getLogger(__name__)

MESSAGE_SEPARATOR = "\n\n━━━━━━━━━━━━━━\n\n"
TELEGRAM_LIMIT = 4096
NBSP = " "  # неразрывный пробел: число не разъедется по строкам на телефоне
MINUS = "−"

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WEEKDAYS_FULL = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")

METRIC_LABELS = {
    "revenue": "Выручка",
    "payments": "Платежи",
    "avg_payment": "Средний платёж",
    "failed_share": "Неуспешные списания",
    "active_subs": "Активные подписки",
    "new_subs": "Новые подписки",
    "cancels": "Отмены",
    "net_growth": "Чистый прирост",
    "churn_7d": "Отток за 7 дней",
    "money_at_risk": "Деньги под угрозой",
    "subs_at_risk": "Подписки под угрозой",
    "recovered_3d_share": "Восстановлено за 3 дня",
    "failed_share_by_method": "Доля отказов по способу оплаты",
}

FACTOR_LABELS = {
    "active_subs": "Подписки",
    "payments_per_sub": "Платежей на подписку",
    "avg_payment": "Средний платёж",
}

# Что проверить, если не прошла проверка качества данных (по номеру проверки).
CHECK_HINTS = {
    1: "есть ли в источнике данные за пропущенные даты; после догрузки перезапустить отчёт за эту дату",
    2: "не оборвалась ли загрузка платежей: какие часы пустые и когда пришла последняя строка",
    3: "нет ли сбоя загрузки или дублей строк; сравнить объём с тем же днём прошлой недели",
    4: "строки с нулевой или отрицательной суммой, неизвестными статусами и подписками, которые кончаются раньше начала",
    5: "справочник цен тарифов: какие интервалы цен пересекаются",
    6: "повторные списания у одной подписки в пределах часа: не нужен ли возврат клиентам",
    7: "расхождение выручки с источником: фильтр по статусу success и границы суток в UTC",
    8: "не загрузились ли одни и те же строки платежей дважды",
    9: "полностью ли загружены подписки и клиенты: у каких строк нет пары",
}

# Что проверить при новом инциденте (по метрике).
METRIC_HINTS = {
    "cancels": "канал, через который идут отмены: массовая отмена у партнёра, сбой интеграции, смена условий",
    "new_subs": "работают ли каналы привлечения и оформление подписки",
    "failed_share": "платёжный шлюз и доли отказов по способам оплаты",
    "money_at_risk": "какие способы оплаты дают отказы и идут ли повторные попытки списания",
    "revenue": "что изменилось: число платежей или средний платёж (см. каскад в сводке)",
    "churn_7d": "отмены по каналам за неделю и нет ли одного источника всплеска",
}
DEFAULT_HINT = "исходные данные за день и последние изменения в продукте и тарифах"


# ---------------------------------------------------------------- форматирование чисел


def _group(n: float, decimals: int = 0) -> str:
    """1234567.8 -> '1 234 568' с неразрывными пробелами и запятой в дробной части."""
    text = f"{abs(n):,.{decimals}f}".replace(",", NBSP).replace(".", ",")
    return (MINUS if n < 0 else "") + text


def fmt_count(n: float | None) -> str:
    return "нет данных" if n is None else _group(round(n))


def fmt_signed_count(n: float | None) -> str:
    if n is None:
        return "нет данных"
    return ("+" if n > 0 else "") + _group(round(n))


def fmt_money(n: float | None, *, signed: bool = False) -> str:
    """Рубли кратко: 357 ₽, 45 000 ₽, 1,23 млн ₽."""
    if n is None:
        return "нет данных"
    sign = "+" if signed and n > 0 else ""
    a = abs(n)
    if a >= 1_000_000_000:
        body = _group(n / 1_000_000_000, 2) + f"{NBSP}млрд"
    elif a >= 1_000_000:
        body = _group(n / 1_000_000, 2) + f"{NBSP}млн"
    elif a >= 100_000:
        body = _group(n / 1_000, 0) + f"{NBSP}тыс"
    else:
        body = _group(n, 0)
    return f"{sign}{body}{NBSP}₽"


def fmt_share(x: float | None) -> str:
    if x is None:
        return "нет данных"
    return _group(x * 100, 1) + "%"


def fmt_signed_share(x: float) -> str:
    return ("+" if x > 0 else "") + fmt_share(x)


def fmt_day(d: date) -> str:
    return f"{d:%d.%m.%Y}, {WEEKDAYS[d.weekday()]}"


# ---------------------------------------------------------------- доступ к метрикам


class _Metrics:
    """Удобный поиск значений по имени, окну и разрезу."""

    def __init__(self, metrics: Iterable[MetricValue]):
        self._items = list(metrics)

    def get(self, name: str, window: str = "day") -> float | None:
        for m in self._items:
            if m.name == name and m.window == window and not m.dims:
                return m.value
        return None

    def has(self, name: str) -> bool:
        return any(m.name == name and not m.dims for m in self._items)

    def by_dim(self, name: str, dim: str, window: str = "day") -> list[tuple[str, float]]:
        """Значения в разрезе ровно по одному ключу dim, по убыванию. У отмен есть
        и другие разрезы (tariff, lifetime, channel + usage), их не смешиваем."""
        out = []
        for m in self._items:
            if m.name == name and m.window == window and set(m.dims) == {dim} and m.value is not None:
                out.append((m.dims[dim], m.value))
        return sorted(out, key=lambda x: x[1], reverse=True)


# ---------------------------------------------------------------- сводка


def _context_line(result: DayResult) -> str:
    ctx = result.context
    weekday = WEEKDAYS_FULL[result.data_day.weekday()]
    day_type = f"{weekday}, {ctx.day_type}" if ctx.day_type else f"{weekday}, тип дня: нет данных"
    if ctx.key_rate:
        rate = f"ключевая ставка {_group(ctx.key_rate.value, 2).rstrip('0').rstrip(',')}% (с {ctx.key_rate.changed_on:%d.%m.%Y})"
    else:
        rate = "ключевая ставка: нет данных"
    return f"{day_type} · {rate}"


def _suspect_metrics(checks: list[CheckResult]) -> dict[str, CheckResult]:
    """Метрики, которым нельзя доверять из-за проваленных проверок 4-9."""
    out: dict[str, CheckResult] = {}
    for c in checks:
        if not c.passed:
            for name in c.metrics:
                out.setdefault(name, c)
    return out


def _mark(names: Iterable[str], anomalies: set[str], suspect: dict[str, CheckResult]) -> str:
    names = list(names)
    marks = ""
    if any(n in anomalies for n in names):
        marks += " ⚠️"
    if any(n in suspect for n in names):
        marks += " ❔"
    return marks


def _metric_lines(result: DayResult) -> list[str]:
    m = _Metrics(result.metrics)
    alarm = {a.metric for a in result.anomalies}
    suspect = _suspect_metrics(result.checks)
    lines: list[str] = []

    def add(text: str, *names: str) -> None:
        lines.append(text + _mark(names, alarm, suspect))

    if m.has("revenue"):
        week = m.get("revenue", "7d")
        tail = f" · за 7 дн {fmt_money(week)}" if week is not None else ""
        add(f"💰 Выручка: {fmt_money(m.get('revenue'))}{tail}", "revenue")
    if m.has("payments") or m.has("avg_payment"):
        add(f"🧾 Платежи: {fmt_count(m.get('payments'))} · средний {fmt_money(m.get('avg_payment'))}",
            "payments", "avg_payment")
    if m.has("failed_share"):
        week = m.get("failed_share", "7d")
        tail = f" · за 7 дн {fmt_share(week)}" if week is not None else ""
        add(f"❌ Неуспешные списания: {fmt_share(m.get('failed_share'))}{tail}", "failed_share")
    if m.has("active_subs"):
        add(f"👥 Активные подписки: {fmt_count(m.get('active_subs'))}", "active_subs")
        groups = dict(m.by_dim("active_subs", "payer"))
        if groups:
            lines.append("   " + " · ".join(f"{p} {fmt_count(groups[p])}" for p in PAYERS if p in groups))
    if m.has("new_subs") or m.has("cancels"):
        net = m.get("net_growth")
        if net is None and m.get("new_subs") is not None and m.get("cancels") is not None:
            net = m.get("new_subs") - m.get("cancels")
        add(f"🔄 Новые {fmt_count(m.get('new_subs'))} · отмены {fmt_count(m.get('cancels'))} · "
            f"прирост {fmt_signed_count(net)}", "new_subs", "cancels", "net_growth")
        top_new = m.by_dim("new_subs", "channel")[:1]
        top_cancel = m.by_dim("cancels", "channel")[:1]
        if top_new or top_cancel:
            parts = []
            if top_new:
                parts.append(f"больше всего новых: {top_new[0][0]}")
            if top_cancel:
                parts.append(f"отмен: {top_cancel[0][0]}")
            lines.append("   " + " · ".join(parts))
    if m.has("churn_7d"):
        churn = m.get("churn_7d", "7d")
        if churn is None:
            churn = m.get("churn_7d")
        add(f"📉 Отток за 7 дней: {fmt_share(churn)}", "churn_7d")
        shares, gone = dict(m.by_dim("churn_7d", "payer", "7d")), dict(m.by_dim("cancels", "payer", "7d"))
        parts = [f"{p} {fmt_share(shares[p])} ({fmt_count(gone.get(p))})" for p in PAYERS[:2] if p in shares]
        if parts:
            lines.append("   " + " · ".join(parts))
    if m.has("money_at_risk"):
        risk = m.get("money_at_risk", "7d")
        if risk is None:
            risk = m.get("money_at_risk")
        rec = m.get("recovered_3d_share", "7d")
        if rec is None:
            rec = m.get("recovered_3d_share")
        tail = f" · восстановлено за 3 дня {fmt_share(rec)}" if rec is not None else ""
        add(f"🔥 Под угрозой за 7 дней: {fmt_money(risk)}{tail}", "money_at_risk", "recovered_3d_share")
        worst = m.by_dim("failed_share_by_method", "method", "7d") or m.by_dim("failed_share_by_method", "method")
        if worst:
            lines.append(f"   больше всего отказов: {worst[0][0]} {fmt_share(worst[0][1])}")
    return lines


def _factor_lines(factor: FactorResult | None) -> list[str]:
    if factor is None:
        return []
    delta = factor.current - factor.base
    pct = f" ({fmt_signed_share(delta / factor.base)})" if factor.base else ""
    lines = [f"📐 Выручка 7 дн к прошлым 7: {fmt_money(delta, signed=True)}{pct}"]
    if factor.steps:
        parts = [f"{FACTOR_LABELS.get(s.factor, s.factor).lower()} {fmt_money(s.contribution, signed=True)}"
                 for s in factor.steps]
        top = max(factor.steps, key=lambda s: abs(s.contribution))
        lines.append("   " + " · ".join(parts))
        if delta and abs(top.contribution) >= 0.6 * abs(delta):
            lines.append(f"   главный фактор: {FACTOR_LABELS.get(top.factor, top.factor).lower()}")
    return lines


def build_summary(result: DayResult) -> str:
    """Текст сводки. Первая строка: даты, вторая: тип дня и ставка ЦБ."""
    lines = [
        f"📊 ПРАЙМ · отчёт за {result.report_date:%d.%m.%Y} (данные за {result.data_day:%d.%m.%Y})",
        _context_line(result),
        "",
    ]

    if not result.day_trusted:
        lines += ["🛑 Данные за день недостоверны: бизнес-алёрты не запускались, подробности ниже.", ""]

    metric_lines = _metric_lines(result)
    lines += metric_lines or ["Метрики за день не посчитаны."]

    gaps = [d for d in bad_days(result.checks) if d < result.data_day]
    if gaps:
        lines += ["", f"🕳 Неполные данные за {', '.join(f'{d:%d.%m}' for d in gaps)}: "
                      "платёжные показатели и каскад, куда попали эти дни, не считаются."]

    factor_lines = _factor_lines(result.factor)
    if factor_lines:
        lines += [""] + factor_lines

    if result.anomalies:
        lines += ["", "⚠️ Вне нормы:"]
        lines += [f"• {a.message}" for a in result.anomalies]

    if result.rules_no_history:
        names = ", ".join(_metric_label(m).lower() for m in result.rules_no_history)
        lines += ["", f"ℹ️ Правила алёртов не проверены, мало истории: {names}"]

    inc = result.incidents
    if inc.still_open:
        lines += ["", "⏳ Продолжаются (повторно не пишу):"]
        lines += [f"• {_metric_label(i.metric)} с {i.opened_on:%d.%m}" for i in inc.still_open]
    if inc.closed:
        lines += ["", "✅ Вернулись в норму:"]
        lines += [f"• {_metric_label(i.metric)} (был с {i.opened_on:%d.%m})" for i in inc.closed]

    suspect = _suspect_metrics(result.checks)
    if suspect:
        lines += ["", "❔ цифра под вопросом: не прошла проверка данных, подробности ниже"]
    return "\n".join(lines)


def _metric_label(name: str) -> str:
    return METRIC_LABELS.get(name, name)


# ---------------------------------------------------------------- предупреждение о данных


def build_data_warning(result: DayResult) -> str | None:
    """Отдельное сообщение о данных, если хоть одна проверка не прошла."""
    failed = [c for c in result.checks if not c.passed]
    if not failed:
        return None
    lines = [f"🛑 Предупреждение о данных · {fmt_day(result.data_day)}"]
    if not result.day_trusted:
        lines.append("Дню нельзя доверять целиком: бизнес-алёрты за него не запускались.")
    else:
        lines.append("День в целом достоверен, но отдельные цифры под вопросом.")
    lines += ["", "Что не так:"]
    for c in sorted(failed, key=lambda c: c.check_id):
        text = f"• Проверка {c.check_id}. {c.name}"
        if c.message:
            text += f": {c.message}"
        if c.metrics:
            text += f" (затронуто: {', '.join(_metric_label(n).lower() for n in c.metrics)})"
        lines.append(text)
    lines += ["", "Что проверить:"]
    seen = set()
    for c in sorted(failed, key=lambda c: c.check_id):
        hint = CHECK_HINTS.get(c.check_id)
        if hint and hint not in seen:
            seen.add(hint)
            lines.append(f"• {hint}")
    return "\n".join(lines)


def build_data_note(result: DayResult) -> str | None:
    """Короткая заметка о WARNING. Продолжающуюся странность не повторяем."""
    notes = [c for c in result.checks if c.status == "warning" and not c.details.get("ongoing")]
    if not notes:
        return None
    lines = [f"ℹ️ Заметка о данных · {fmt_day(result.data_day)}"]
    lines += [f"• Проверка {c.check_id}. {c.name}: {c.message}" for c in notes]
    lines.append("Это не алёрт о бизнесе: по этим проверкам день не забракован.")
    return "\n".join(lines)


# ---------------------------------------------------------------- алёрты


def _anomaly_for(incident: Incident, anomalies: list[Anomaly]) -> Anomaly | None:
    for a in anomalies:
        if a.key == incident.key:
            return a
    return None


SHARE_METRICS = frozenset({"failed_share", "churn_7d", "recovered_3d_share", "failed_share_by_method"})
MONEY_METRICS = frozenset({"revenue", "avg_payment", "money_at_risk"})


def _value_format(metric: str):
    """Как показать значение метрики: доля в процентах, деньги в рублях, иначе штуки."""
    if metric in SHARE_METRICS:
        return fmt_share
    if metric in MONEY_METRICS:
        return fmt_money
    return fmt_count


def build_alert(incident: Incident, result: DayResult) -> str:
    """Сообщение о новом инциденте: что случилось, что изменилось, что проверить."""
    a = _anomaly_for(incident, result.anomalies)
    lines = [f"🚨 {_metric_label(incident.metric)} · {fmt_day(result.data_day)}"]
    lines.append(a.message if a else incident.reason or "сработало правило аномалий")

    if a and a.norm:
        ratio = a.value / a.norm if a.norm else None
        fmt = _value_format(incident.metric)
        changed = f"{fmt(a.value)} при норме ~{fmt(a.norm)}"
        if ratio and ratio >= 1.5:
            changed += f" (×{_group(ratio, 0 if ratio >= 10 else 1)})"
        lines += ["", f"Что изменилось: {changed}"]
    lines += [f"Что проверить: {METRIC_HINTS.get(incident.metric, DEFAULT_HINT)}"]
    lines += ["", "Пока инцидент открыт, повторно не пишу. О возврате в норму будет строка в сводке."]
    return "\n".join(lines)


# ---------------------------------------------------------------- каскад


def waterfall_png(factor: FactorResult, report_date: date) -> bytes:
    """Каскадная диаграмма «7 дней против предыдущих 7» в PNG.

    Столбцы: выручка прошлой недели, вклад каждого фактора, выручка текущей.
    Рост синий, падение красный, итоги серые; подпись со знаком над каждым
    столбцом, поэтому цвет не единственный носитель смысла.
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ink, ink2, grid = "#191919", "#666666", "#e7e7e7"
    up, down, total = "#257de0", "#ec4647", "#9a9a9a"

    cur_start = report_date - timedelta(days=7)
    prev_start = report_date - timedelta(days=14)
    labels = [f"{prev_start:%d.%m}-{cur_start - timedelta(days=1):%d.%m}"]
    labels += [FACTOR_LABELS.get(s.factor, s.factor).replace(" на ", "\nна ") for s in factor.steps]
    labels += [f"{cur_start:%d.%m}-{report_date - timedelta(days=1):%d.%m}"]

    bottoms, heights, colors, texts = [0.0], [factor.base], [total], [fmt_money(factor.base)]
    level = factor.base
    for s in factor.steps:
        bottoms.append(level if s.contribution >= 0 else level + s.contribution)
        heights.append(abs(s.contribution))
        colors.append(up if s.contribution >= 0 else down)
        texts.append(fmt_money(s.contribution, signed=True))
        level += s.contribution
    bottoms.append(0.0)
    heights.append(factor.current)
    colors.append(total)
    texts.append(fmt_money(factor.current))

    tops = [b + h for b, h in zip(bottoms, heights)]
    lo, hi = min(bottoms[1:-1] + [factor.base, factor.current]), max(tops)
    span = (hi - lo) or abs(hi) or 1.0
    ymin = lo - span * 0.8
    truncated = ymin > 0
    ymin = max(ymin, 0.0)

    fig, ax = plt.subplots(figsize=(7.2, 5.4), dpi=180)
    x = range(len(heights))
    shown_bottoms = [max(b, ymin) for b in bottoms]
    shown_heights = [t - sb for t, sb in zip(tops, shown_bottoms)]
    ax.bar(x, shown_heights, bottom=shown_bottoms, color=colors, width=0.62, edgecolor="white", linewidth=2)

    # соединительные линии: уровень выручки после каждого столбца
    for i in range(len(heights) - 1):
        y = _level_after(factor, i)
        ax.plot([i + 0.31, i + 0.69], [y, y], color=ink2, linewidth=1, linestyle=(0, (2, 2)))
    for i, (t, txt) in enumerate(zip(tops, texts)):
        ax.text(i, t + span * 0.03, txt, ha="center", va="bottom", fontsize=11, color=ink)

    ax.set_xticks(list(x), labels, fontsize=10, color=ink2)
    ax.set_ylim(ymin, hi + span * 0.25)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: fmt_money(v)))
    ax.tick_params(axis="y", labelsize=9, colors=ink2, length=0)
    ax.tick_params(axis="x", length=0)
    ax.grid(axis="y", color=grid, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#c2c2c2")

    delta = factor.current - factor.base
    ax.set_title(f"Выручка за 7 дней: {fmt_money(delta, signed=True)} к прошлой неделе",
                 loc="left", fontsize=13, color=ink, pad=22)
    sub = "Вклад факторов, цепные подстановки"
    if truncated:
        sub += " · шкала не от нуля"
    ax.text(0, 1.02, sub, transform=ax.transAxes, fontsize=10, color=ink2)

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white", metadata={"Software": None})
    plt.close(fig)
    return buf.getvalue()


def _level_after(factor: FactorResult, i: int) -> float:
    """Уровень выручки после столбца i (0 = база, дальше после i шагов)."""
    return factor.base + sum(s.contribution for s in factor.steps[:i])


# ---------------------------------------------------------------- этап


def build_messages(result: DayResult, *, params: dict[str, Any] | None = None) -> list[str]:
    """Сообщения дня по порядку: сводка, предупреждение и заметка о данных, новые инциденты."""
    params = params or {}
    limit = int(params.get("max_length", TELEGRAM_LIMIT))
    messages = [build_summary(result)]
    warning = build_data_warning(result)
    if warning:
        messages.append(warning)
    note = build_data_note(result)
    if note:
        messages.append(note)
    messages += [build_alert(i, result) for i in result.incidents.opened]
    for i, text in enumerate(messages):
        if len(text) > limit:
            log.warning("Сообщение %d длиннее %d символов, будет разбито при отправке", i + 1, limit)
    return messages


def build_report(result: DayResult, *, params: dict[str, Any]) -> Report:
    """Этап pipeline: сводка, предупреждения и алёрты одним Report."""
    params = params or {}
    text = MESSAGE_SEPARATOR.join(build_messages(result, params=params))
    chart = None
    if result.factor is not None and params.get("chart", True):
        try:
            chart = waterfall_png(result.factor, result.report_date)
        except Exception:
            # Без картинки сводка всё равно полезна: не роняем день из-за графика.
            log.exception("Не удалось нарисовать каскад за %s", result.report_date)
    return Report(text=text, chart_png=chart)


def split_messages(text: str) -> list[str]:
    """Обратная операция к build_report: части Report.text по разделителю."""
    return [part for part in text.split(MESSAGE_SEPARATOR) if part.strip()]
