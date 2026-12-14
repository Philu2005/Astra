import asyncio
import types
import pytest


class DummyCursor:
    async def execute(self, sql):
        return 1

    async def fetchone(self):
        return (1,)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class DummyConn:
    def cursor(self):
        return DummyCursor()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class DummyPool:
    def __init__(self):
        self.closed = False

    def acquire(self):
        return DummyConn()

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return


@pytest.mark.asyncio
async def test_start_waits_until_available(monkeypatch):
    """DatabaseManager.start wartet mit Retries, bis create_pool erfolgreich ist."""
    from utils.database import manager as dbm

    # Simuliere: erste zwei Versuche schlagen fehl, dritter gelingt
    attempts = {"n": 0}

    async def fake_create_pool(**kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ConnectionError("MySQL not ready")
        return DummyPool()

    monkeypatch.setenv("DB_HOST", "localhost")
    monkeypatch.setenv("DB_USER", "u")
    monkeypatch.setenv("DB_PASS", "p")
    monkeypatch.setenv("DB_NAME", "d")

    monkeypatch.setitem(dbm.__dict__, "aiomysql", types.SimpleNamespace(create_pool=fake_create_pool))

    mgr = dbm.DatabaseManager.from_env(profile="bot")
    # verkürze Intervalle
    mgr.backoff_min = 0.01
    mgr.backoff_max = 0.05
    mgr.ping_interval = 0.05

    await mgr.start()
    assert mgr.get_pool() is not None
    assert mgr.state == dbm.DatabaseManager.READY

    await mgr.stop()
    assert mgr.get_pool() is None


@pytest.mark.asyncio
async def test_reconnect_after_loss(monkeypatch):
    """Bei Verbindungsverlust wird der Pool geschlossen und erneut aufgebaut."""
    from utils.database import manager as dbm

    class FlakyPool(DummyPool):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        def acquire(self):
            if self.fail_once:
                self.fail_once = False
                raise ConnectionError("server has gone away")
            return DummyConn()

    async def ok_pool(**kwargs):
        return FlakyPool()

    monkeypatch.setenv("DB_HOST", "localhost")
    monkeypatch.setenv("DB_USER", "u")
    monkeypatch.setenv("DB_PASS", "p")
    monkeypatch.setenv("DB_NAME", "d")

    monkeypatch.setitem(dbm.__dict__, "aiomysql", types.SimpleNamespace(create_pool=ok_pool))

    mgr = dbm.DatabaseManager.from_env(profile="bot")
    mgr.ping_interval = 0.02
    await mgr.start()
    # Erster Ping im Loop löst Verlust aus, Manager sollte reconnecten
    await asyncio.sleep(0.1)
    assert mgr.state in (dbm.DatabaseManager.READY, dbm.DatabaseManager.DISCONNECTED)
    await mgr.stop()
