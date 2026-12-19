"""Агент мониторинга на локальной модели: общее ядро двух режимов.

* prime.bot.agent: ответы на вопросы в Telegram;
* prime.investigator: расследование сбоя данных или инцидента по метрике.

Оба режима получают одинаковый контекст (context.py) и одинаковые
инструменты (tools.py). Модель вызывается в llm.py, по одному запросу за раз
(lock.py). Агент ничего не меняет: обе базы открываются только на чтение.
"""

from prime.agent.llm import AgentError, LLMSettings

__all__ = ["AgentError", "LLMSettings"]
