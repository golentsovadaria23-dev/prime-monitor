"""Хуки: когда мониторинг сам запускает агента-расследователя.

* on_data_failure: не прошла проверка качества данных (FAIL). Вызывается один
  раз на серию дней: если та же проверка упала и в прошлом отчёте, расследование
  уже было. WARNING агента не запускает.
* on_alert: открылся новый инцидент по метрике.

Оба вызываются из pipeline после записи дня и только если отправка включена
(без --no-send). Агент стартует отдельным процессом, и сводка его не ждёт.
Предупреждение о данных и алёрт к этому моменту уже ушли вместе со сводкой.

params: раздел [investigator] config.toml плюс out (канал сводки) и config_path.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from prime.types import CheckResult, DayResult, Incident

log = logging.getLogger(__name__)


def on_data_failure(checks: list[CheckResult], result: DayResult, *, params: dict[str, Any]) -> None:
    """Проверки checks не прошли впервые: расследовать сбой данных."""
    log.warning("Сбой данных в отчёте за %s: проверки %s", result.report_date, [c.check_id for c in checks])
    _launch(["--date", result.report_date.isoformat()], params)


def on_alert(incident: Incident, result: DayResult, *, params: dict[str, Any]) -> None:
    """Новый инцидент по метрике: расследовать причину."""
    if incident.id is not None:
        _launch(["--incident", str(incident.id)], params)


def _launch(args: list[str], params: dict[str, Any]) -> None:
    if not params.get("enabled", True):
        log.info("Расследования выключены в config.toml ([investigator] enabled)")
        return
    out = "telegram" if params.get("out", "telegram") == "telegram" else "file"
    cmd = [sys.executable, "-m", "prime.investigator", *args, "--out", out,
           "--config", str(params.get("config_path", "config.toml"))]
    log_dir = Path(params.get("log_dir", "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
    # ход работы процесс пишет сам в prime.log, сюда попадёт только падение до настройки журнала
    with (log_dir / "investigator.err").open("ab") as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, **flags)
    log.info("Расследование запущено отдельным процессом %d: %s", proc.pid, " ".join(args))
