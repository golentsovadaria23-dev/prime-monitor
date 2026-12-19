"""Агент-расследователь (доп. компонент).

Запускается отдельным процессом из notify/hooks.py:

    uv run python -m prime.investigator --date 2026-04-15      не прошли проверки данных
    uv run python -m prime.investigator --incident 12          открылся инцидент по метрике
    ... --out stdout                                           показать вывод, никуда не отправлять

Код находит таблицу и час отклонения, локальная модель проверяет версии и
пишет вывод. Он сохраняется в таблицу investigations (data/prime.db) и уходит
в Telegram ответом на сводку. В ПРАЙМ расследователь ничего не меняет.
"""

from prime.investigator.agent import Case, Finding, investigate

__all__ = ["Case", "Finding", "investigate"]
