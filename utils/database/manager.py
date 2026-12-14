import asyncio
import logging
import os
import random
import threading
from typing import Optional, Callable, Awaitable, Any


logger = logging.getLogger("astra.db")


class PoolProxy:
    """
    Dünner Proxy, der Aufrufe (insb. acquire()) stets an den aktuellsten
    aiomysql.Pool delegiert. Dadurch bleiben bestehende Referenzen (z. B. in
    Cogs: self.pool) nach einem Reconnect funktionsfähig, ohne den echten Pool
    loop-übergreifend zu teilen.
    """

    def __init__(self, get_pool_fn: Callable[[], Any]):
        self._get_pool = get_pool_fn

    def __getattr__(self, item):
        pool = self._get_pool()
        if pool is None:
            raise RuntimeError("Database pool is not ready")
        return getattr(pool, item)

    # explizit, da häufig verwendet
    def acquire(self, *args, **kwargs):
        pool = self._get_pool()
        if pool is None:
            raise RuntimeError("Database pool is not ready")
        return pool.acquire(*args, **kwargs)


class DatabaseManager:
    """
    Gemeinsamer Datenbank-Manager mit identischer Init-/Recovery-Logik für
    Bot (im bestehenden asyncio-Loop) und Internal API (dedizierter Thread-Loop).

    Nutzung (Bot):
        db = DatabaseManager.from_env(profile="bot")
        await db.start()  # wartet mit Backoff bis MySQL erreichbar
        pool_proxy = db.pool_proxy  # kann als self.pool verwendet werden

    Nutzung (API, Thread-Loop):
        db = DatabaseManager.from_env(profile="api")
        db.start_in_thread()
        # db.run_coro(coro) um Async-Funktionen im API-Loop auszuführen
    """

    # Health-States
    CONNECTING = "connecting"
    READY = "ready"
    DISCONNECTED = "disconnected"
    STOPPING = "stopping"
    STOPPED = "stopped"

    def __init__(self,
                 host: str,
                 port: int,
                 user: str,
                 password: str,
                 db: str,
                 *,
                 minsize: int = 1,
                 maxsize: int = 10,
                 autocommit: bool = True,
                 pool_recycle: Optional[int] = None,
                 connect_timeout: Optional[int] = 5,
                 charset: str = "utf8mb4",
                 log_prefix: str = "[DATABASE]",
                 ping_interval: int = 60,
                 backoff_min: float = 1.0,
                 backoff_max: float = 30.0,
                 ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.db = db
        self.minsize = minsize
        self.maxsize = maxsize
        self.autocommit = autocommit
        self.pool_recycle = pool_recycle
        self.connect_timeout = connect_timeout
        self.charset = charset
        self.log_prefix = log_prefix
        self.ping_interval = ping_interval
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max

        # Async-Kontext
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._pool = None
        self._state = self.STOPPED
        self._lock = asyncio.Lock()
        self._ping_task: Optional[asyncio.Task] = None
        self._stopping = False

        # Thread-Loop-Modus (für API)
        self._thread: Optional[threading.Thread] = None
        self._thread_start_evt: Optional[threading.Event] = None

        # Proxy für Alt-Referenzen (Cogs)
        self.pool_proxy = PoolProxy(self.get_pool)

    # ---------- Fabrik aus ENV ----------
    @classmethod
    def from_env(cls, *, profile: str):
        if profile == "bot":
            host = os.getenv("DB_HOST")
            user = os.getenv("DB_USER")
            password = os.getenv("DB_PASS")
            db_name = os.getenv("DB_NAME")
            port = int(os.getenv("DB_PORT", "3306"))

            # Behalte bisherige Semantik: Bot verwendet bisher maxsize=50 (prüfbar/änderbar später)
            return cls(
                host=host or "localhost",
                port=port,
                user=user or "",
                password=password or "",
                db=db_name or "",
                minsize=int(os.getenv("DB_MIN_SIZE", "1")),
                maxsize=int(os.getenv("DB_MAX_SIZE", "50")),
                autocommit=True,
                pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "3600")),
                connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "5")),
                charset=os.getenv("DB_CHARSET", "utf8mb4"),
                log_prefix="[DATABASE][BOT]",
            )

        if profile == "api":
            host = os.getenv("ASTRA_API_DB_HOST")
            port = int(os.getenv("ASTRA_API_DB_PORT", "3306"))
            user = os.getenv("ASTRA_API_DB_USER")
            password = os.getenv("ASTRA_API_DB_PASSWORD")
            db_name = os.getenv("ASTRA_API_DB_NAME")

            return cls(
                host=host or "127.0.0.1",
                port=port,
                user=user or "",
                password=password or "",
                db=db_name or "",
                minsize=int(os.getenv("ASTRA_API_DB_MIN_SIZE", "1")),
                maxsize=int(os.getenv("ASTRA_API_DB_MAX_SIZE", "10")),
                autocommit=True,
                pool_recycle=int(os.getenv("ASTRA_API_DB_POOL_RECYCLE", "3600")),
                connect_timeout=int(os.getenv("ASTRA_API_DB_CONNECT_TIMEOUT", "5")),
                charset=os.getenv("ASTRA_API_DB_CHARSET", "utf8mb4"),
                log_prefix="[DATABASE][API]",
            )

        raise ValueError(f"Unknown profile: {profile}")

    # ---------- Öffentliche API (Bot / Async-Modus) ----------
    async def start(self) -> None:
        """Startet (oder stellt wieder her) und wartet, bis MySQL erreichbar ist."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        await self._ensure_started_with_retry()
        self._ensure_ping_task()

    async def stop(self) -> None:
        self._stopping = True
        self._state = self.STOPPING
        if self._ping_task:
            self._ping_task.cancel()
            try:
                await self._ping_task
            except Exception:
                pass
            self._ping_task = None
        await self._close_pool()
        self._state = self.STOPPED

    def get_pool(self):
        return self._pool

    @property
    def state(self) -> str:
        return self._state

    # ---------- Öffentliche API (API / Thread-Loop-Modus) ----------
    def start_in_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread_start_evt = threading.Event()
        self._thread = threading.Thread(target=self._thread_main, name="astra-db-loop", daemon=True)
        self._thread.start()
        # Warten bis erste Entscheidung (bereit oder weiter verbindend) getroffen wurde
        # Wir geben nicht sofort auf; State kann CONNECTING bleiben, bis MySQL da ist
        if self._thread_start_evt is not None:
            self._thread_start_evt.wait(timeout=10)

    def run_coro(self, coro: Awaitable[Any], timeout: Optional[float] = None):
        loop = self._loop
        if loop is None:
            raise RuntimeError("DB event loop not available")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def stop_threaded(self) -> None:
        thread = self._thread
        loop = self._loop
        self._stopping = True
        self._state = self.STOPPING
        if loop is not None:
            async def _shutdown():
                try:
                    await self._close_pool()
                except Exception:
                    pass
            try:
                asyncio.run_coroutine_threadsafe(_shutdown(), loop).result(timeout=5)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None:
            try:
                thread.join(timeout=5)
            except Exception:
                pass
        self._state = self.STOPPED
        self._thread = None
        self._loop = None
        self._thread_start_evt = None

    # ---------- Interner Thread-Loop ----------
    def _thread_main(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._ensure_started_with_retry(signal_start_evt=True))
            self._ensure_ping_task()
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop=loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    # ---------- Kernlogik ----------
    async def _ensure_started_with_retry(self, signal_start_evt: bool = False):
        backoff = self.backoff_min
        first_signal_sent = False
        while not self._stopping:
            ok = await self._try_init_pool()
            if ok:
                self._state = self.READY
                logger.info(f"{self.log_prefix} Pool initialized successfully.")
                if signal_start_evt and self._thread_start_evt and not first_signal_sent:
                    self._thread_start_evt.set()
                    first_signal_sent = True
                return
            # fehlgeschlagen → warten und erneut versuchen
            self._state = self.CONNECTING
            if signal_start_evt and self._thread_start_evt and not first_signal_sent:
                # Signal: wir leben, sind aber noch am Verbinden
                self._thread_start_evt.set()
                first_signal_sent = True
            jitter = random.uniform(0, 0.4 * backoff)
            wait_s = min(self.backoff_max, backoff + jitter)
            logger.warning(f"{self.log_prefix} MySQL not available yet. Retrying in {wait_s:.1f}s...")
            try:
                await asyncio.sleep(wait_s)
            except asyncio.CancelledError:
                return
            backoff = min(self.backoff_max, max(self.backoff_min * 2, backoff * 1.7))

    async def _try_init_pool(self) -> bool:
        import aiomysql  # lazy import im Event-Loop
        async with self._lock:
            # bereits vorhanden?
            if self._pool is not None:
                return True
            self._state = self.CONNECTING
            try:
                kwargs = dict(
                    host=self.host,
                    port=self.port,
                    user=self.user,
                    password=self.password,
                    db=self.db,
                    autocommit=self.autocommit,
                    minsize=self.minsize,
                    maxsize=self.maxsize,
                    charset=self.charset,
                )
                if self.pool_recycle is not None:
                    kwargs["pool_recycle"] = int(self.pool_recycle)
                if self.connect_timeout is not None:
                    kwargs["connect_timeout"] = int(self.connect_timeout)

                self._pool = await aiomysql.create_pool(**kwargs)

                # Sofortiger leichter Healthcheck
                try:
                    async with self._pool.acquire() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute("SELECT 1")
                            await cur.fetchone()
                except Exception:
                    # Pool schließen, als nicht erfolgreich werten
                    try:
                        self._pool.close()
                        await self._pool.wait_closed()
                    except Exception:
                        pass
                    self._pool = None
                    return False

                logger.info(f"{self.log_prefix} MySQL connection established.")
                return True
            except Exception as e:
                safe_msg = str(e).splitlines()[0][:500]
                logger.warning(f"{self.log_prefix} Connection attempt failed: {type(e).__name__}: {safe_msg}")
                self._pool = None
                return False

    async def _close_pool(self):
        async with self._lock:
            if self._pool is not None:
                try:
                    self._pool.close()
                    await self._pool.wait_closed()
                except Exception as e:
                    logger.warning(f"{self.log_prefix} Pool close failed: {e}")
                finally:
                    self._pool = None

    def _ensure_ping_task(self):
        if self._ping_task is None and self._loop is not None:
            self._ping_task = self._loop.create_task(self._ping_loop())

    async def _ping_loop(self):
        # leichte Health-Pings + Reconnect-Erkennung/Recovery
        while not self._stopping:
            try:
                pool = self._pool
                if pool is None:
                    # versuchen zu verbinden
                    await self._ensure_started_with_retry()
                else:
                    # Health-Ping
                    try:
                        async with pool.acquire() as conn:
                            async with conn.cursor() as cur:
                                await cur.execute("SELECT 1")
                                await cur.fetchone()
                        if self._state != self.READY:
                            self._state = self.READY
                            logger.info(f"{self.log_prefix} Connection restored.")
                    except Exception as e:
                        # Verbindung verloren → Pool schließen und reconnecten
                        safe_msg = str(e).splitlines()[0][:500]
                        logger.warning(f"{self.log_prefix} Connection lost: {type(e).__name__}: {safe_msg}")
                        await self._close_pool()
                        self._state = self.DISCONNECTED
                await asyncio.sleep(self.ping_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"{self.log_prefix} Ping loop exception: {e}")
                await asyncio.sleep(self.ping_interval)
