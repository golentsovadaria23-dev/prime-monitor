"""Договор этапов: функции в модулях этапов вызываются так же, как
заглушки в pipeline.STAGES (см. docs/interfaces.md).

pipeline передаёт позиционные аргументы по порядку, а остальные по имени.
Поэтому сверяем число позиционных аргументов и имена именованных.
Тест ловит расхождение подписи сразу, а не в день запуска по расписанию.
Модули, которых ещё нет, пропускаются.
"""

import importlib
import inspect

import pytest

from prime import pipeline

P = inspect.Parameter
POSITIONAL = (P.POSITIONAL_ONLY, P.POSITIONAL_OR_KEYWORD)


def _split(func):
    params = list(inspect.signature(func).parameters.values())
    positional = [p for p in params if p.kind in POSITIONAL]
    keyword = {p.name: p for p in params if p.kind is P.KEYWORD_ONLY}
    has_kwargs = any(p.kind is P.VAR_KEYWORD for p in params)
    return positional, keyword, has_kwargs


@pytest.mark.parametrize("name", sorted(pipeline.STAGES))
def test_stage_signature_matches_stub(name):
    module_name, func_name, stub = pipeline.STAGES[name]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        pytest.skip(f"{module_name} ещё не написан")
    if not hasattr(module, func_name):
        pytest.skip(f"в {module_name} ещё нет {func_name}")
    where = f"{module_name}.{func_name}"

    exp_pos, exp_kw, _ = _split(stub)
    real_pos, real_kw, real_kwargs = _split(getattr(module, func_name))

    assert len(real_pos) >= len(exp_pos), f"{where}: нужно {len(exp_pos)} позиционных аргумента"
    extra_pos = [p.name for p in real_pos[len(exp_pos):] if p.default is P.empty]
    assert not extra_pos, f"{where}: лишние обязательные аргументы {extra_pos}"

    if not real_kwargs:
        missing = [k for k in exp_kw if k not in real_kw]
        assert not missing, f"{where}: не принимает именованные аргументы {missing}"
    extra_kw = [k for k, p in real_kw.items() if k not in exp_kw and p.default is P.empty]
    assert not extra_kw, f"{where}: лишние обязательные аргументы {extra_kw}"


def test_checks_are_listed():
    from prime import checks

    assert len(checks.DAY_CHECKS) + len(checks.VALUE_CHECKS) == len(checks.NAMES) == 10
