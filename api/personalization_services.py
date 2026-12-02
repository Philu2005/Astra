import os
from typing import Optional


async def _ensure_row(pool, guild_id: int) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT IGNORE INTO guild_personalization (guild_id, nickname, avatar_path, banner_path, updated_at)
                VALUES (%s, NULL, NULL, NULL, CURRENT_TIMESTAMP)
                """,
                (guild_id,)
            )


async def load_personalization(pool, guild_id: int) -> dict:
    """Lädt die Personalisierung für eine Guild. Gibt Default-Werte zurück, falls nicht vorhanden."""
    await _ensure_row(pool, guild_id)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT nickname, avatar_path, banner_path FROM guild_personalization WHERE guild_id=%s",
                (guild_id,)
            )
            row = await cur.fetchone()
            if not row:
                return {"nickname": None, "avatar_path": None, "banner_path": None}
            nickname, avatar_path, banner_path = row
            return {
                "nickname": nickname,
                "avatar_path": avatar_path,
                "banner_path": banner_path,
            }


async def save_nickname(pool, guild_id: int, nickname: Optional[str]) -> None:
    await _ensure_row(pool, guild_id)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE guild_personalization SET nickname=%s, updated_at=CURRENT_TIMESTAMP WHERE guild_id=%s",
                (nickname, guild_id)
            )


async def save_avatar_path(pool, guild_id: int, rel_path: Optional[str]) -> None:
    await _ensure_row(pool, guild_id)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE guild_personalization SET avatar_path=%s, updated_at=CURRENT_TIMESTAMP WHERE guild_id=%s",
                (rel_path, guild_id)
            )


async def save_banner_path(pool, guild_id: int, rel_path: Optional[str]) -> None:
    await _ensure_row(pool, guild_id)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE guild_personalization SET banner_path=%s, updated_at=CURRENT_TIMESTAMP WHERE guild_id=%s",
                (rel_path, guild_id)
            )


async def reset_personalization(pool, guild_id: int) -> dict:
    """Setzt DB-Einträge zurück und gibt alte Pfade zurück, damit der Aufrufer Dateien bereinigen kann."""
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT avatar_path, banner_path FROM guild_personalization WHERE guild_id=%s",
                (guild_id,)
            )
            row = await cur.fetchone()
            old_avatar, old_banner = (row or (None, None))
            await cur.execute(
                """
                UPDATE guild_personalization
                SET nickname=NULL, avatar_path=NULL, banner_path=NULL, updated_at=CURRENT_TIMESTAMP
                WHERE guild_id=%s
                """,
                (guild_id,)
            )
            return {"old_avatar": old_avatar, "old_banner": old_banner}
