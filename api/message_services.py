import typing as T


async def load_welcome_config(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT channelID, message, mode FROM welcome WHERE guildID=%s",
                (guild_id,),
            )
            row = await cur.fetchone()
            if not row:
                return {"enabled": False, "channel_id": None, "message": None, "mode": None}
            channel_id, message, mode = row
            return {
                "enabled": True,
                "channel_id": int(channel_id) if channel_id else None,
                "message": message or "",
                "mode": (mode or "").lower(),
            }


async def save_welcome_config(
    pool,
    guild_id: int,
    *,
    channel_id: int,
    message: str | None,
    mode: str,
) -> None:
    mode_norm = (mode or "").lower()
    if mode_norm not in ("banner", "embed"):
        raise ValueError("Invalid mode; expected 'banner' or 'embed'")
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Upsert
            await cur.execute(
                "SELECT 1 FROM welcome WHERE guildID=%s",
                (guild_id,),
            )
            exists = await cur.fetchone() is not None
            if exists:
                await cur.execute(
                    "UPDATE welcome SET channelID=%s, message=%s, mode=%s WHERE guildID=%s",
                    (channel_id, message, mode_norm, guild_id),
                )
            else:
                await cur.execute(
                    "INSERT INTO welcome (guildID, channelID, message, mode) VALUES (%s,%s,%s,%s)",
                    (guild_id, channel_id, message, mode_norm),
                )


async def delete_welcome_config(pool, guild_id: int) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM welcome WHERE guildID=%s", (guild_id,))


async def load_leave_config(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT channelID, msg FROM leavemsg WHERE guildID=%s",
                (guild_id,),
            )
            row = await cur.fetchone()
            if not row:
                return {"enabled": False, "channel_id": None, "message": None}
            channel_id, message = row
            return {
                "enabled": True,
                "channel_id": int(channel_id) if channel_id else None,
                "message": message or "",
            }


async def save_leave_config(
    pool,
    guild_id: int,
    *,
    channel_id: int,
    message: str | None,
) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM leavemsg WHERE guildID=%s",
                (guild_id,),
            )
            exists = await cur.fetchone() is not None
            if exists:
                await cur.execute(
                    "UPDATE leavemsg SET channelID=%s, msg=%s WHERE guildID=%s",
                    (channel_id, message, guild_id),
                )
            else:
                await cur.execute(
                    "INSERT INTO leavemsg (guildID, channelID, msg) VALUES (%s,%s,%s)",
                    (guild_id, channel_id, message),
                )


async def delete_leave_config(pool, guild_id: int) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM leavemsg WHERE guildID=%s", (guild_id,))
