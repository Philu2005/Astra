import os
import threading
import asyncio
import atexit
import logging
from typing import Optional, Any

from dotenv import load_dotenv
from utils.database import DatabaseManager

logger = logging.getLogger("astra.api.db")


class _ApiDBManager:
    """Dünne Hülle um die gemeinsame Database-Utility für die Internal API.

    Bewahrt die bestehende Architektur (dedizierter Event-Loop-Thread), nutzt aber
    zentrale Init-/Retry-/Recovery-Logik.
    """

    def __init__(self):
        self._mgr: Optional[DatabaseManager] = None

    # ---- öffentliche API ----
    def start(self) -> None:
        # .env vom VPS (falls vorhanden) laden, ohne bestehende Variablen zu überschreiben
        try:
            load_dotenv("/root/Astra/.env", override=False)
        except Exception:
            pass

        if self._mgr is None:
            self._mgr = DatabaseManager.from_env(profile="api")
            self._mgr.start_in_thread()

    def stop(self) -> None:
        if self._mgr is not None:
            self._mgr.stop_threaded()

    def run_coro(self, coro, timeout: Optional[float] = None) -> Any:
        if not self._mgr:
            raise RuntimeError("DB manager not started")
        return self._mgr.run_coro(coro, timeout=timeout)

    def get_pool(self):
        if not self._mgr:
            return None
        # Für API geben wir den echten Pool zurück; Aufrufer sollen ihn jeweils frisch holen
        return self._mgr.get_pool()

    def is_ready(self) -> bool:
        return bool(self._mgr and self._mgr.state == DatabaseManager.READY and self._mgr.get_pool() is not None)


# Singleton-Instanz
api_db = _ApiDBManager()


# Beim Prozessende automatisch stoppen
atexit.register(api_db.stop)
