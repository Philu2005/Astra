import aiomysql
from typing import Any


async def fetch_rr_panels(pool: aiomysql.Pool, guild_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """
                SELECT message_id, channel_id, style, embed_title, embed_description, created_at
                FROM reactionrole_messages
                WHERE guild_id=%s
                ORDER BY created_at DESC
                """,
                (guild_id,),
            )
            rows = await cur.fetchall() or []
            return [
                {
                    "message_id": int(r["message_id"]),
                    "channel_id": int(r["channel_id"]),
                    "style": r.get("style"),
                    "embed_title": r.get("embed_title"),
                    "embed_description": r.get("embed_description"),
                    "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
                }
                for r in rows
            ]


async def fetch_rr_panel_detail(pool: aiomysql.Pool, guild_id: int, message_id: int) -> dict | None:
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """
                SELECT message_id, guild_id, channel_id, style, embed_title, embed_description, created_at
                FROM reactionrole_messages
                WHERE guild_id=%s AND message_id=%s
                LIMIT 1
                """,
                (guild_id, message_id),
            )
            msg = await cur.fetchone()
            if not msg:
                return None

            await cur.execute(
                """
                SELECT id, role_id, label, emoji
                FROM reactionrole_entries
                WHERE message_id=%s
                ORDER BY id ASC
                """,
                (message_id,),
            )
            entries = await cur.fetchall() or []

            return {
                "message_id": int(msg["message_id"]),
                "guild_id": int(msg["guild_id"]),
                "channel_id": int(msg["channel_id"]),
                "style": msg.get("style"),
                "embed_title": msg.get("embed_title"),
                "embed_description": msg.get("embed_description"),
                "created_at": msg.get("created_at").isoformat() if msg.get("created_at") else None,
                "entries": [
                    {
                        "id": int(e["id"]),
                        "role_id": str(e.get("role_id")),
                        "label": e.get("label"),
                        "emoji": e.get("emoji"),
                    }
                    for e in entries
                ],
            }


async def insert_rr_panel(
    pool: aiomysql.Pool,
    message_id: int,
    guild_id: int,
    channel_id: int,
    style: str,
    embed_title: str,
    embed_description: str | None,
    entries: list[dict],
) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO reactionrole_messages
                (message_id, guild_id, channel_id, style, embed_title, embed_description)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (message_id, guild_id, channel_id, style, embed_title, embed_description),
            )
            for r in entries:
                await cur.execute(
                    """
                    INSERT INTO reactionrole_entries (message_id, role_id, label, emoji)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (message_id, int(r["role_id"]), r.get("label") or "", r.get("emoji")),
                )
            await conn.commit()


async def delete_rr_panel(pool: aiomysql.Pool, guild_id: int, message_id: int) -> int:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM reactionrole_messages WHERE guild_id=%s AND message_id=%s",
                (guild_id, message_id),
            )
            await conn.commit()
            return int(cur.rowcount or 0)
