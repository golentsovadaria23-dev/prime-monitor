"""Обработка одного дня от начала до конца: run_day().

Цепочка этапов (README, «Как устроен запуск»):

  1. context   внешние источники: ставка ЦБ и тип дня
  2. checks    проверки качества данных
  3. metrics   метрики 1-7
  4. factor    факторный анализ 7 дней против 7
  5. rules     правила аномалий (только если день достоверен)
  6. incidents открытие и закрытие инцидентов
  7. report    текст сводки и картинка каскада
  8. deliver   Telegram, консоль или файл
  9. save      результаты и отметка «день обработан» одной транзакцией
 10. хуки      on_data_failure по новым сбоям данных и on_alert по новым инцидентам:
               после записи, запускают агента-расследователя отдельным процессом

Сами этапы живут в своих модулях (см. STAGES и docs/interfaces.md).
Пока модуль этапа не написан, работает заглушка из этого файла, поэтому
цепочка запускается целиком с первого дня разработки.
"""

from __future__ import annotations

import importlib
import logging
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from prime import quality, storage
from prime.types import (
    Anomaly,
    CheckResult,
    DayContext,
    DayResult,
    FactorResult,
    Incident,
    IncidentUpdate,
    KeyRate,
    MetricValue,
    Report,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunOptions:
    """Что делать с готовым отчётом. Собирает cli.py из аргументов и config.toml."""

    out: str = "telegram"  # telegram | stdout | file
    send: bool = True  # False: посчитать и сохранить, никуда не отправлять (--no-send)
    out_dir: Path = Path("reports")
    telegram_token: str | None = None
    telegram_chat_ids: tuple[str, ...] = ()  # сводка уходит в каждый чат
    schema: str = "prime"
    params: dict[str, dict[str, Any]] | None = None  # разделы этапов из config.toml
    config_path: Path = Path("config.toml")  # его же получает процесс расследователя
    log_dir: Path = Path("logs")
    agent: bool = True  # False: сервис без агента, хуки расследования не вызываются (--no-agent)

    def stage(self, name: str) -> dict[str, Any]:
        return dict((self.params or {}).get(name, {}))


# ---------------------------------------------------------------- заглушки


def _stub_key_rate(day: date, *, store: sqlite3.Connection | None = None) -> KeyRate | None:
    return None


def _stub_day_type(day: date, *, store: sqlite3.Connection | None = None) -> str | None:
    return None


def _stub_checks(engine, report_date: date, *, schema: str, params: dict) -> list[CheckResult]:
    return []


def _stub_metrics(engine, report_date: date, *, schema: str, params: dict) -> list[MetricValue]:
    return []


def _stub_factor(engine, report_date: date, *, schema: str, params: dict) -> FactorResult | None:
    return None


def _stub_rules(result: DayResult, *, history: Callable, params: dict) -> list[Anomaly]:
    return []


def _stub_incidents(
    open_incidents: list[Incident],
    anomalies: list[Anomaly],
    report_date: date,
    *,
    params: dict,
    day_trusted: bool = True,
    checked=None,
) -> IncidentUpdate:
    """Простейшая логика: новое событие открывает инцидент, пропавшее закрывает.
    В недостоверный день ничего не закрываем: правила не запускались. Если задан
    checked, закрываем только инциденты проверенных правил."""
    by_key = {i.key: i for i in open_incidents}
    if not day_trusted:
        return IncidentUpdate(still_open=list(open_incidents))
    fired = {a.key: a for a in anomalies}
    opened = [
        Incident(key=a.key, metric=a.metric, opened_on=report_date, reason=a.message)
        for k, a in fired.items() if k not in by_key
    ]
    done = None if checked is None else set(checked)
    gone = {k for k in by_key if k not in fired and (done is None or k in done)}
    closed = [replace(i, status="closed", closed_on=report_date) for k, i in by_key.items() if k in gone]
    still = [i for k, i in by_key.items() if k not in gone]
    return IncidentUpdate(opened=opened, closed=closed, still_open=still)


def _stub_report(result: DayResult, *, params: dict) -> Report:
    lines = [f"ПРАЙМ: отчёт за {result.report_date:%d.%m.%Y} (данные за {result.data_day:%d.%m.%Y})"]
    ctx = result.context
    lines.append(f"Тип дня: {ctx.day_type or 'нет данных'}")
    if ctx.key_rate:
        lines.append(f"Ключевая ставка: {ctx.key_rate.value:g}% с {ctx.key_rate.changed_on:%d.%m.%Y}")
    if not result.day_trusted:
        failed = ", ".join(c.name for c in result.checks if c.day_level and not c.passed)
        lines.append(f"⚠ Данные за день недостоверны ({failed}), бизнес-алёрты не запускались")
    for m in result.metrics:
        if not m.dims:
            lines.append(f"{m.name} [{m.window}]: {m.value}")
    for a in result.anomalies:
        lines.append(f"⚠ {a.message}")
    if len(lines) == 2 and result.day_trusted:
        lines.append("(этапы ещё не подключены: работают заглушки)")
    return Report(text="\n".join(lines))


def _stub_send_report(report: Report, *, token: str, chat_id) -> None:
    raise RuntimeError("Модуль notify/telegram.py ещё не написан: используйте --out stdout или --out file")


def _stub_on_alert(incident: Incident, result: DayResult, *, params: dict) -> None:
    log.info("on_alert (заглушка): %s", incident.key)


def _stub_on_data_failure(checks: list[CheckResult], result: DayResult, *, params: dict) -> None:
    log.info("on_data_failure (заглушка): %s", [c.check_id for c in checks])


# ---------------------------------------------------------------- реестр этапов

# имя этапа -> (модуль, функция, заглушка). Владельцы модулей пишут функцию
# с этим именем и подписью заглушки; pipeline подхватит её сам.
STAGES: dict[str, tuple[str, str, Callable]] = {
    "key_rate": ("prime.external", "get_key_rate", _stub_key_rate),
    "day_type": ("prime.external", "get_day_type", _stub_day_type),
    "checks": ("prime.checks", "run_checks", _stub_checks),
    "metrics": ("prime.analytics.metrics", "compute_metrics", _stub_metrics),
    "factor": ("prime.analytics.factor", "factor_analysis", _stub_factor),
    "rules": ("prime.alerts.rules", "evaluate", _stub_rules),
    "incidents": ("prime.alerts.incidents", "update_incidents", _stub_incidents),
    "report": ("prime.report", "build_report", _stub_report),
    "send_report": ("prime.notify.telegram", "send_report", _stub_send_report),
    "on_alert": ("prime.notify.hooks", "on_alert", _stub_on_alert),
    "on_data_failure": ("prime.notify.hooks", "on_data_failure", _stub_on_data_failure),
}

_resolved: dict[str, Callable] = {}

# Этап, который выполнялся последним. Если день упал, cli.py берёт отсюда
# название этапа для алёрта о сбое.
current_stage: str | None = None


def stage(name: str) -> Callable:
    """Реализация этапа (или заглушка), которая при вызове отмечает current_stage."""
    func = _resolve(name)

    def call(*args: Any, **kwargs: Any) -> Any:
        global current_stage
        current_stage = name
        return func(*args, **kwargs)

    return call


def _resolve(name: str) -> Callable:
    """Найти реализацию этапа; если модуля или функции ещё нет, вернуть заглушку."""
    if name in _resolved:
        return _resolved[name]
    module_name, func_name, stub = STAGES[name]
    func = stub
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Заглушка только если не найден сам модуль этапа. Если внутри
        # модуля не нашлась библиотека, это настоящая ошибка.
        if exc.name is None or not module_name.startswith(exc.name):
            raise
        log.debug("Этап %s: модуля %s нет, работает заглушка", name, module_name)
    else:
        if hasattr(module, func_name):
            func = getattr(module, func_name)
        else:
            log.warning("Этап %s: в %s нет функции %s, работает заглушка", name, module_name, func_name)
    _resolved[name] = func
    return func


# ---------------------------------------------------------------- один день


def run_day(
    report_date: date,
    *,
    engine: Any,
    store: sqlite3.Connection,
    options: RunOptions,
    run_id: int | None = None,
) -> DayResult:
    """Обработать одну дату отчёта и сохранить результат.

    engine: подключение к ПРАЙМ (sqlalchemy.Engine), store: локальная база.
    Если любой этап падает, исключение уходит наверх и день не отмечается
    обработанным: следующий запуск --next возьмёт его снова.
    """
    global current_stage
    current_stage = None
    result = DayResult(report_date=report_date)
    schema = options.schema
    log.info("День %s: старт", report_date)

    result.context = DayContext(
        key_rate=stage("key_rate")(report_date, store=store),
        day_type=stage("day_type")(result.data_day, store=store),
    )

    result.checks = list(stage("checks")(engine, report_date, schema=schema, params=options.stage("checks")))
    for c in result.checks:
        numbers = {k: v for k, v in c.details.items() if k not in ("status", "bad_days")}
        log.log(logging.INFO if c.passed else logging.WARNING, "День %s: проверка %d «%s»: %s%s %s", report_date,
                c.check_id, c.name, c.status, f", {c.message}" if c.message else "", numbers or "")
    if not result.day_trusted:
        log.warning("День %s недостоверен: бизнес-алёрты не запускаются", report_date)

    result.metrics = list(stage("metrics")(engine, report_date, schema=schema, params=options.stage("metrics")))
    result.factor = stage("factor")(engine, report_date, schema=schema, params=options.stage("factor"))
    quality.block_untrusted(result, recovery_days=int(options.stage("metrics").get("recovery_days", 3)))

    if result.day_trusted:
        history = partial(storage.metric_history, store)
        result.anomalies = list(stage("rules")(result, history=history, params=options.stage("alerts")))

    result.incidents = stage("incidents")(
        storage.open_incidents(store, before=report_date),
        result.anomalies,
        report_date,
        params=options.stage("alerts"),
        day_trusted=result.day_trusted,
        checked=result.rules_checked,
    )
    result.report = stage("report")(result, params=options.stage("report"))

    if options.send:
        deliver(result, options)

    current_stage = "save_day"
    storage.save_day(store, result, run_id)

    for i in result.incidents.opened:
        log.warning("День %s: открыт инцидент %s (id %s): %s", report_date, i.key, i.id, i.reason)
    for i in result.incidents.closed:
        log.info("День %s: закрыт инцидент %s (id %s)", report_date, i.key, i.id)
    if options.send and not options.agent:
        log.info("День %s: агент выключен, расследования не запускаются", report_date)
    elif options.send:
        notify_data_failure(result, options, storage.failed_checks(store, report_date - timedelta(days=1)))
        notify_incidents(result, options)
    log.info(
        "День %s: готово (проверок %d, метрик %d, аномалий %d, новых инцидентов %d)",
        report_date, len(result.checks), len(result.metrics),
        len(result.anomalies), len(result.incidents.opened),
    )
    return result


def deliver(result: DayResult, options: RunOptions) -> None:
    """Отправить сводку в выбранный канал. Хук по инцидентам вызывает notify_incidents."""
    report = result.report
    if report is None:
        return
    if options.out == "stdout":
        sys.stdout.write(report.text + "\n")
    elif options.out == "file":
        options.out_dir.mkdir(parents=True, exist_ok=True)
        path = options.out_dir / f"report_{result.report_date.isoformat()}.txt"
        path.write_text(report.text + "\n", encoding="utf-8")
        if report.chart_png:
            path.with_suffix(".png").write_bytes(report.chart_png)
        log.info("Сводка записана в %s", path)
    elif options.out == "telegram":
        if not options.telegram_token or not options.telegram_chat_ids:
            raise RuntimeError(
                "Для --out telegram нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_IDS в .env "
                "(или telegram.chat_id в config.toml)"
            )
        stage("send_report")(report, token=options.telegram_token, chat_id=list(options.telegram_chat_ids))
    else:
        raise ValueError(f"Неизвестный канал вывода: {options.out}")


def hook_params(options: RunOptions) -> dict[str, Any]:
    return options.stage("investigator") | {
        "out": options.out, "config_path": options.config_path, "log_dir": options.log_dir}


def notify_data_failure(result: DayResult, options: RunOptions, failed_before: dict[int, str]) -> None:
    """Хук on_data_failure, если упала проверка, которая в прошлом отчёте не падала.

    failed_before: проваленные проверки отчёта за предыдущую дату. Серия дней с той же
    проверкой даёт одно расследование, в первый день. Сбой хука день не роняет.
    """
    global current_stage
    new = [c for c in result.checks if not c.passed and c.check_id not in failed_before]
    if new:
        try:
            stage("on_data_failure")(new, result, params=hook_params(options))
        except Exception:
            log.exception("Хук on_data_failure за %s упал", result.report_date)
    current_stage = None


def notify_incidents(result: DayResult, options: RunOptions) -> None:
    """Хук on_alert по каждому новому инциденту.

    Вызывается после save_day: только тогда у инцидента есть id в data/prime.db,
    по которому агент-расследователь его найдёт (--incident <id>). День к этому
    моменту уже записан, поэтому сбой хука пишется в журнал и день не роняет.
    """
    global current_stage
    for incident in result.incidents.opened:
        try:
            stage("on_alert")(incident, result, params=hook_params(options))
        except Exception:
            log.exception("Хук on_alert по инциденту %s (id %s) упал", incident.key, incident.id)
    current_stage = None
