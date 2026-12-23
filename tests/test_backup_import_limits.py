import asyncio
import unittest

import discord
from discord.ext import commands


class DummyBot(commands.Bot):
    def __init__(self):
        # discord.py >= 2.x benötigt intents als Pflicht‑Argument
        intents = discord.Intents.none()
        super().__init__(command_prefix="!", intents=intents)
        # Minimale Attribute, die in Cogs erwartet werden könnten
        self.pool = None


class BackupImportLimitsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Lazy import, um Testlauf ohne vollständiges Bot-Setup zu ermöglichen
        from cogs.backups import BackupCog, MAX_COMPRESSED_BACKUP_BYTES
        self.BackupCog = BackupCog
        self.MAX_COMPRESSED = MAX_COMPRESSED_BACKUP_BYTES
        # Minimaler Bot, Pool wird in Grenzfall nicht benötigt
        self.bot = DummyBot()
        self.cog = self.BackupCog(self.bot)

    async def test_rejects_too_large_compressed_blob(self):
        # Erzeuge Daten größer als erlaubtes komprimiertes Limit
        too_big = b"0" * (self.MAX_COMPRESSED + 1)
        with self.assertRaises(commands.UserInputError):
            await self.cog._import_backup_bytes(too_big, guild_id=123, overwrite=False)


if __name__ == "__main__":
    asyncio.run(unittest.main())
