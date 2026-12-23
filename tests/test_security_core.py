import unittest


class FakeRequest:
    def __init__(self, headers):
        self.headers = headers


class IPCAuthTest(unittest.TestCase):
    def test_ipc_auth_rejects_wrong_key(self):
        from utils.ipc_server import BotIPC
        class DummyBot:
            pass
        ipc = BotIPC(DummyBot(), secret="supersecret")
        ok_right = ipc._auth(FakeRequest({"X-Astra-IPC-Key": "supersecret"}))
        ok_wrong = ipc._auth(FakeRequest({"X-Astra-IPC-Key": "wrong"}))
        ok_missing = ipc._auth(FakeRequest({}))
        self.assertTrue(ok_right)
        self.assertFalse(ok_wrong)
        self.assertFalse(ok_missing)


import asyncio
import discord
from discord.ext import commands


class DummyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        super().__init__(command_prefix="!", intents=intents)
        self.pool = None


class FakeCursor:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, q, args):
        self._q = q
        self._args = args

    async def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def cursor(self, kind=None):
        return FakeCursor(self._row)


class FakePool:
    def __init__(self, row):
        self._row = row

    def acquire(self):
        return FakeConn(self._row)


class BackupGuildIsolationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from cogs.backups import BackupCog
        self.bot = DummyBot()
        self.cog = BackupCog(self.bot)

    async def test_fetch_backup_guild_mismatch_raises(self):
        # Simuliere ein Backup, das einer anderen Guild gehört
        row = {"code": "ABC", "guild_id": 2222, "data_blob": b"{}"}
        self.cog.pool = FakePool(row)
        from discord.ext import commands as dcommands
        with self.assertRaises(dcommands.UserInputError):
            await self.cog._fetch_backup("ABC", guild_id=1111)
