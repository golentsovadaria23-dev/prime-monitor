"""Договор этапов: функции из pipeline.STAGES принимают то, что передаёт pipeline
(см. docs/interfaces.md).

pipeline передаёт позиционные аргументы по порядку, а остальные по имени.
Поэтому сверяем число позиционных аргументов и имена именованных.
Тест ловит расхождение подписи сразу, а не в день запуска по расписанию.
"""

import importlib
import inspect

import pytest

from prime import pipeline

P = inspect.Parameter
POSITIONAL = (P.POSITIONAL_ONLY, P.POSITIONAL_OR_KEYWORD)


# этап -> (сколько позиционных аргументов, имена именованных)
CONTRACT = {
    "key_rate": (1, {"store"}),
    "day_type": (1, {"store"}),
    "checks": (2, {"schema", "params"}),
    "metrics": (2, {"schema", "params"}),
    "factor": (2, {"schema", "params"}),
    "rules": (1, {"history", "params"}),
    "incidents": (3, {"params", "day_trusted", "checked"}),
    "report": (1, {"params"}),
    "send_report": (1, {"token", "chat_id"}),
    "on_alert": (2, {"params"}),
    "on_data_failure": (2, {"params"}),
}


def _split(func):
    params = list(inspect.signature(func).parameters.values())
    positional = [p for p in params if p.kind in POSITIONAL]
    keyword = {p.name: p for p in params if p.kind is P.KEYWORD_ONLY}
    has_kwargs = any(p.kind is P.VAR_KEYWORD for p in params)
    return positional, keyword, has_kwargs


def test_contract_covers_all_stages():
    assert set(CONTRACT) == set(pipeline.STAGES)


@pytest.mark.parametrize("name", sorted(pipeline.STAGES))
def test_stage_signature(name):
    module_name, func_name = pipeline.STAGES[name]
    func = getattr(importlib.import_module(module_name), func_name)
    where = f"{module_name}.{func_name}"
    count, exp_kw = CONTRACT[name]
    real_pos, real_kw, real_kwargs = _split(func)

    assert len(real_pos) >= count, f"{where}: нужно {count} позиционных аргумента"
    extra_pos = [p.name for p in real_pos[count:] if p.default is P.empty]
    assert not extra_pos, f"{where}: лишние обязательные аргументы {extra_pos}"

    if not real_kwargs:
        missing = [k for k in exp_kw if k not in real_kw]
        assert not missing, f"{where}: не принимает именованные аргументы {missing}"
    extra_kw = [k for k, p in real_kw.items() if k not in exp_kw and p.default is P.empty]
    assert not extra_kw, f"{where}: лишние обязательные аргументы {extra_kw}"


def test_checks_are_listed():
    from prime import checks

    assert len(checks.DAY_CHECKS) + len(checks.VALUE_CHECKS) == len(checks.NAMES) == 10
