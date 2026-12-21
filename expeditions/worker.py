"""Автозапуск начислений только при загрузке веб-приложения."""

import logging
import time
from threading import Lock, Thread

from django.conf import settings
from django.core.management import call_command
from django.db import connections

logger = logging.getLogger("django.codeforces")
_guard = Lock()
_thread: Thread | None = None


def _run() -> None:
    while True:
        try:
            call_command("sync_solutions", watch=True)
        except Exception:
            # Например, веб-процесс запустили раньше, чем завершились миграции.
            logger.exception("Проверка Codeforces прервалась. Новый запуск через 30 секунд.")
        finally:
            connections.close_all()
        time.sleep(30)


def start_worker() -> None:
    """WSGI и ASGI могут загрузиться в одном процессе. SQL и HTTP идут только в потоке."""
    global _thread
    if not settings.CODEFORCES_AUTOSTART:
        return
    with _guard:
        if _thread is None or not _thread.is_alive():
            _thread = Thread(target=_run, name="codeforces-rewards", daemon=True)
            _thread.start()
