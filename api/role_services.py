import aiomysql
from typing import Optional


async def load_autorole_config(pool: aiomysql.Pool, guild_id: int) -> dict:
    """Lädt die Autorole-Konfiguration für eine Guild.

    Tabelle: autorole (guildID, botRoleID, botEnabled, joinRoleID, joinEnabled)
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT botRoleID, botEnabled, joinRoleID, joinEnabled
                FROM autorole
                WHERE guildID = %s
                """,
                (guild_id,),
            )
            row = await cur.fetchone()

    if not row:
        return {
            "join_enabled": False,
            "join_role_id": None,
            "bot_enabled": False,
            "bot_role_id": None,
        }

    bot_role_id, bot_enabled, join_role_id, join_enabled = row
    return {
        "join_enabled": bool(join_enabled),
        "join_role_id": int(join_role_id) if join_role_id else None,
        "bot_enabled": bool(bot_enabled),
        "bot_role_id": int(bot_role_id) if bot_role_id else None,
    }


async def save_autorole_config(
    pool: aiomysql.Pool,
    guild_id: int,
    join_enabled: Optional[bool] = None,
    join_role_id: Optional[int] = None,
    bot_enabled: Optional[bool] = None,
    bot_role_id: Optional[int] = None,
) -> dict:
    """Schreibt (insert/update) die Autorole-Konfiguration atomar.

    - Legt bei Bedarf einen neuen Datensatz an.
    - Gibt die gespeicherte Konfiguration zurück.
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT guildID FROM autorole WHERE guildID = %s",
                (guild_id,),
            )
            exists = await cur.fetchone()

            if exists:
                # Bestehende Werte laden, um partielle Updates zu unterstützen
                await cur.execute(
                    """
                    SELECT botRoleID, botEnabled, joinRoleID, joinEnabled
                    FROM autorole WHERE guildID = %s
                    """,
                    (guild_id,),
                )
                row = await cur.fetchone() or (None, 0, None, 0)
                cur_bot_role_id, cur_bot_enabled, cur_join_role_id, cur_join_enabled = row

                new_bot_role_id = bot_role_id if bot_role_id is not None else cur_bot_role_id
                new_bot_enabled = int(bot_enabled) if bot_enabled is not None else int(cur_bot_enabled)
                new_join_role_id = join_role_id if join_role_id is not None else cur_join_role_id
                new_join_enabled = int(join_enabled) if join_enabled is not None else int(cur_join_enabled)

                await cur.execute(
                    """
                    UPDATE autorole
                    SET botRoleID=%s, botEnabled=%s, joinRoleID=%s, joinEnabled=%s
                    WHERE guildID=%s
                    """,
                    (
                        new_bot_role_id,
                        new_bot_enabled,
                        new_join_role_id,
                        new_join_enabled,
                        guild_id,
                    ),
                )
            else:
                await cur.execute(
                    """
                    INSERT INTO autorole (guildID, botRoleID, botEnabled, joinRoleID, joinEnabled)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        guild_id,
                        bot_role_id if bot_role_id is not None else None,
                        int(bot_enabled) if bot_enabled is not None else 0,
                        join_role_id if join_role_id is not None else None,
                        int(join_enabled) if join_enabled is not None else 0,
                    ),
                )

            await conn.commit()

    # Rückgabewerte neu laden
    return await load_autorole_config(pool, guild_id)
