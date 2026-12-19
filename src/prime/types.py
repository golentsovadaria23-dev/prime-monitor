"""Общие типы, которыми обмениваются этапы обработки дня.

Этот файл: договор между модулями. Каждый этап получает и возвращает
только эти структуры, поэтому модули можно писать параллельно и не
заглядывать друг к другу в код. Менять поля можно только по договорённости
(см. docs/interfaces.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

Window = Literal["day", "7d"]
DayType = Literal["рабочий", "выходной", "праздник"]


@dataclass(frozen=True)
class KeyRate:
    """Ключевая ставка ЦБ на дату отчёта."""

    value: float  # в процентах, например 16.0
    changed_on: date  # дата последнего изменения ставки


@dataclass(frozen=True)
class DayContext:
    """Внешний контекст дня: ставка ЦБ и тип дня. Любое поле может быть None,
    если внешний источник недоступен: отчёт всё равно строится."""

    key_rate: KeyRate | None = None
    day_type: DayType | None = None


@dataclass(frozen=True)
class CheckResult:
    """Результат одной проверки качества данных.

    check_id: номер проверки (1-10, docs/monitoring/data_quality.md).
    day_level=True для проверок 1-3: провал любой из них делает день
    недостоверным, и бизнес-алёрты за этот день не запускаются.
    metrics: имена метрик, которым нельзя доверять при провале (для 4-9).
    """

    check_id: int
    name: str
    passed: bool
    day_level: bool
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    metrics: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        """fail, pass, warning или skipped. Последние два лежат в details["status"]
        и проверку не проваливают: см. prime/checks.py."""
        return "fail" if not self.passed else str(self.details.get("status", "pass"))


# Группы подписок: была успешная оплата; пробная без оплат; не пробная без оплат.
PAYERS = ("платящие", "пробные", "без оплаты")


@dataclass(frozen=True)
class MetricValue:
    """Одно значение метрики.

    name: машинное имя: revenue, payments, avg_payment, failed_share,
    active_subs, new_subs, cancels, net_growth, churn_7d, money_at_risk,
    recovered_3d_share, failed_share_by_method и т. п.
    window: 'day' (отчётный день, то есть сутки перед датой отчёта) или
    '7d' (7 суток перед датой отчёта). Границы полуоткрытые, в UTC:
    day = [report_date - 1, report_date), 7d = [report_date - 7, report_date).
    dims: разрез, например {"channel": "partner_telecom"}
    или {"method": "card"}; пустой словарь означает итог без разреза.
    """

    name: str
    window: Window
    value: float | None
    dims: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FactorStep:
    """Вклад одного фактора в изменение выручки (шаг каскада)."""

    factor: str  # active_subs | payments_per_sub | avg_payment
    contribution: float


@dataclass(frozen=True)
class FactorResult:
    """Факторный анализ «7 дней против предыдущих 7».

    base: выручка предыдущей недели, current: текущей,
    steps: вклады по порядку подстановки; base + сумма вкладов = current.
    factors_base / factors_current: значения факторов по неделям.
    """

    base: float
    current: float
    steps: list[FactorStep]
    factors_base: dict[str, float] = field(default_factory=dict)
    factors_current: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Anomaly:
    """Срабатывание правила аномалий за день.

    key: устойчивый ключ события для дедупликации, например
    'cancels_above_norm'. Пока инцидент с этим ключом открыт,
    повторное сообщение не отправляется.
    """

    key: str
    metric: str
    value: float
    norm: float | None
    message: str  # готовая строка для сводки
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class Incident:
    """Инцидент в локальном хранилище."""

    key: str
    metric: str
    opened_on: date
    status: Literal["open", "closed"] = "open"
    reason: str = ""
    closed_on: date | None = None
    id: int | None = None


@dataclass(frozen=True)
class IncidentUpdate:
    """Что изменилось в инцидентах за день.

    opened: новые инциденты: по ним уходит одно сообщение и вызывается хук.
    closed: инциденты, которые закрылись сегодня.
    still_open: продолжающиеся, по ним повторно не пишем.
    """

    opened: list[Incident] = field(default_factory=list)
    closed: list[Incident] = field(default_factory=list)
    still_open: list[Incident] = field(default_factory=list)


@dataclass(frozen=True)
class Report:
    """Готовая сводка: текст и, при наличии, картинка каскада в PNG."""

    text: str
    chart_png: bytes | None = None


@dataclass
class DayResult:
    """Всё, что посчитано за один день. Это то, что пишет storage.py.

    report_date: дата отчёта (ключ в processed_days). Данные берутся строго
    до неё: отчёт за 24.08 описывает 23.08, его неделя 17-23.08.
    """

    report_date: date
    context: DayContext = field(default_factory=DayContext)
    checks: list[CheckResult] = field(default_factory=list)
    metrics: list[MetricValue] = field(default_factory=list)
    factor: FactorResult | None = None
    anomalies: list[Anomaly] = field(default_factory=list)
    # Ключи правил, которые в этот день действительно сравнили с нормой (заполняет
    # alerts.rules.evaluate). Инцидент закрывается только по проверенному правилу.
    # None: правила не сообщили, что проверяли, и закрывается всё без срабатывания.
    rules_checked: frozenset[str] | None = None
    # Метрики, правила по которым пропущены из-за короткой истории (тоже заполняет evaluate).
    # Сводка пишет о них прямо, чтобы «не проверяли» не читалось как «всё в норме».
    rules_no_history: tuple[str, ...] = ()
    incidents: IncidentUpdate = field(default_factory=IncidentUpdate)
    report: Report | None = None

    @property
    def data_day(self) -> date:
        """Отчётный день: сутки, которые описывает отчёт."""
        return self.report_date - timedelta(days=1)

    @property
    def day_trusted(self) -> bool:
        """День достоверен, если прошли все проверки уровня дня (1-3)."""
        return all(c.passed for c in self.checks if c.day_level)
