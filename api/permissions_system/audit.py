from __future__ import annotations

from typing import Iterable, Optional


CREATE_TABLE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS permissions_audit (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        guild_id BIGINT UNSIGNED NOT NULL,
        actor_id BIGINT UNSIGNED NULL,
        actor_name VARCHAR(100) NULL,
        target_type ENUM('permission','role','channel','unknown') NOT NULL DEFAULT 'permission',
        permission_key VARCHAR(64) NULL,
        action ENUM('granted','revoked','updated') NOT NULL,
        channel_id BIGINT UNSIGNED NULL,
        module_impact VARCHAR(200) NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (id),
        KEY idx_guild (guild_id),
        KEY idx_created (created_at),
        KEY idx_guild_created (guild_id, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """
)


async def insert_event(pool, *, guild_id: int, actor_id: int | None, actor_name: str | None, target_type: str,
                       permission_key: str | None, action: str, channel_id: int | None, module_impact: Iterable[str] | None) -> int:
    mods = ",".join(module_impact) if module_impact else None
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO permissions_audit (guild_id, actor_id, actor_name, target_type, permission_key, action, channel_id, module_impact)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (guild_id, actor_id, actor_name, target_type, permission_key, action, channel_id, mods)
            )
            return cur.lastrowid


async def list_events(pool, guild_id: int, *, limit: int = 50, cursor: Optional[int] = None) -> tuple[list[dict], Optional[int]]:
    limit = max(1, min(100, int(limit or 50)))
    params: list = [guild_id]
    where_extra = ""
    if cursor:
        where_extra = " AND id < %s"
        params.append(int(cursor))

    sql = (
        "SELECT id, guild_id, actor_id, actor_name, target_type, permission_key, action, channel_id, module_impact, created_at "
        "FROM permissions_audit WHERE guild_id=%s" + where_extra + " ORDER BY id DESC LIMIT %s"
    )
    params.append(limit + 1)

    items: list[dict] = []
    next_cursor: Optional[int] = None
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
            for r in rows[:limit]:
                mods = []
                if r[8]:
                    mods = [m for m in str(r[8]).split(",") if m]
                items.append({
                    "id": f"evt_{r[0]}",
                    "timestamp": (r[9].isoformat() if hasattr(r[9], 'isoformat') else str(r[9])),
                    "actor": {"id": str(r[2]) if r[2] else None, "name": r[3]},
                    "change": {
                        "target": r[4],
                        "key": r[5],
                        "action": r[6],
                        "context": {"channelId": str(r[7]) if r[7] else None},
                    },
                    "moduleImpact": mods,
                })

            if len(rows) > limit:
                next_cursor = int(rows[limit - 1][0])

    return items, next_cursor
