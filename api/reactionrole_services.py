import aiomysql
from typing import Any


async def fetch_rr_panels(pool: aiomysql.Pool, guild_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            # Versuche erweiterte Felder (embed_color, embed_image, embed_thumbnail) zu lesen;
            # Falls nicht vorhanden, auf Basisspalten zurückfallen.
            try:
                await cur.execute(
                    """
                    SELECT message_id, channel_id, style, embed_title, embed_description,
                           embed_color, embed_image, embed_thumbnail
                    FROM reactionrole_messages
                    WHERE guild_id=%s
                    ORDER BY message_id DESC
                    """,
                    (guild_id,),
                )
            except Exception:
                await cur.execute(
                    """
                    SELECT message_id, channel_id, style, embed_title, embed_description
                    FROM reactionrole_messages
                    WHERE guild_id=%s
                    ORDER BY message_id DESC
                    """,
                    (guild_id,),
                )
            rows = await cur.fetchall() or []
            return [
                {
                    # Snowflakes als Strings zurückgeben, um Präzisionsverlust im JS-Frontend zu vermeiden
                    "message_id": str(r["message_id"]) if r.get("message_id") is not None else None,
                    "channel_id": str(r["channel_id"]) if r.get("channel_id") is not None else None,
                    "style": r.get("style"),
                    "embed_title": r.get("embed_title"),
                    "embed_description": r.get("embed_description"),
                    "embed_color": r.get("embed_color"),
                    "embed_image": r.get("embed_image"),
                    "embed_thumbnail": r.get("embed_thumbnail"),
                    # created_at existiert in AstraDB/AstraDev nicht; API-Vertrag behält Feld bei
                    "created_at": None,
                }
                for r in rows
            ]


async def fetch_rr_panel_detail(pool: aiomysql.Pool, guild_id: int, message_id: int) -> dict | None:
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            try:
                await cur.execute(
                    """
                    SELECT message_id, guild_id, channel_id, style, embed_title, embed_description,
                           embed_color, embed_image, embed_thumbnail
                    FROM reactionrole_messages
                    WHERE guild_id=%s AND message_id=%s
                    LIMIT 1
                    """,
                    (guild_id, message_id),
                )
            except Exception:
                await cur.execute(
                    """
                    SELECT message_id, guild_id, channel_id, style, embed_title, embed_description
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
                # Snowflakes als Strings zurückgeben, um Präzisionsverlust zu vermeiden
                "message_id": str(msg["message_id"]) if msg.get("message_id") is not None else None,
                "guild_id": str(msg["guild_id"]) if msg.get("guild_id") is not None else None,
                "channel_id": str(msg["channel_id"]) if msg.get("channel_id") is not None else None,
                "style": msg.get("style"),
                "embed_title": msg.get("embed_title"),
                "embed_description": msg.get("embed_description"),
                "embed_color": msg.get("embed_color"),
                "embed_image": msg.get("embed_image"),
                "embed_thumbnail": msg.get("embed_thumbnail"),
                # created_at existiert in AstraDB/AstraDev nicht; API-Vertrag behält Feld bei
                "created_at": None,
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
    *,
    embed_color: str | None = None,
    embed_image: str | None = None,
    embed_thumbnail: str | None = None,
) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Versuche erweiterten INSERT (mit Color/Image/Thumb); falle zurück auf Basis-INSERT
            try:
                await cur.execute(
                    """
                    INSERT INTO reactionrole_messages
                    (message_id, guild_id, channel_id, style, embed_title, embed_description,
                     embed_color, embed_image, embed_thumbnail)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (message_id, guild_id, channel_id, style, embed_title, embed_description,
                     embed_color, embed_image, embed_thumbnail),
                )
            except Exception:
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


async def update_rr_meta(
    pool: aiomysql.Pool,
    guild_id: int,
    message_id: int,
    *,
    embed_title: str | None = None,
    embed_description: str | None = None,
    embed_color: str | None = None,
    embed_image: str | None = None,
    embed_thumbnail: str | None = None,
    style: str | None = None,
) -> int:
    """Aktualisiert Metafelder eines Panels. Gibt Anzahl geänderter Zeilen zurück (0/1)."""
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            fields: list[str] = []
            vals: list[Any] = []
            if embed_title is not None:
                fields.append("embed_title=%s"); vals.append(embed_title)
            if embed_description is not None:
                fields.append("embed_description=%s"); vals.append(embed_description)
            if style is not None:
                fields.append("style=%s"); vals.append(style)
            # Erweiterte Felder versuchen; falls Spalten fehlen, auf Fehler reagieren, aber nicht crashen
            ext_pairs: list[tuple[str, Any]] = []
            if embed_color is not None:
                ext_pairs.append(("embed_color=%s", embed_color))
            if embed_image is not None:
                ext_pairs.append(("embed_image=%s", embed_image))
            if embed_thumbnail is not None:
                ext_pairs.append(("embed_thumbnail=%s", embed_thumbnail))
            fields_ext = list(fields)
            vals_ext = list(vals)
            for f, v in ext_pairs:
                fields_ext.append(f); vals_ext.append(v)
            if not fields_ext:
                return 0
            try:
                q = f"UPDATE reactionrole_messages SET {', '.join(fields_ext)} WHERE guild_id=%s AND message_id=%s"
                vals_ext.extend([guild_id, message_id])
                await cur.execute(q, tuple(vals_ext))
            except Exception:
                # Fallback ohne die erweiterten Felder
                if not fields:
                    return 0
                q = f"UPDATE reactionrole_messages SET {', '.join(fields)} WHERE guild_id=%s AND message_id=%s"
                vals.extend([guild_id, message_id])
                await cur.execute(q, tuple(vals))
            await conn.commit()
            return int(cur.rowcount or 0)


async def replace_rr_entries(pool: aiomysql.Pool, message_id: int, entries: list[dict]) -> None:
    """Ersetzt alle Einträge eines Panels durch die übergebenen."""
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM reactionrole_entries WHERE message_id=%s", (message_id,))
            for r in entries:
                await cur.execute(
                    """
                    INSERT INTO reactionrole_entries (message_id, role_id, label, emoji)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (message_id, int(r["role_id"]), r.get("label") or "", r.get("emoji")),
                )
            await conn.commit()


async def update_rr_message_channel(
    pool: aiomysql.Pool,
    guild_id: int,
    old_message_id: int,
    new_message_id: int,
    new_channel_id: int,
) -> int:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE reactionrole_messages SET message_id=%s, channel_id=%s WHERE guild_id=%s AND message_id=%s",
                (new_message_id, new_channel_id, guild_id, old_message_id),
            )
            await conn.commit()
            return int(cur.rowcount or 0)
