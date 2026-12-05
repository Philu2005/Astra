import logging
from typing import Any, Iterable


logger = logging.getLogger("astra.api.moderation_services")


# -----------------------------
# WARNINGS (warns)
# -----------------------------


async def fetch_warns(pool, guild_id: int, user_id: int) -> list[dict]:
    """Liest Verwarnungen eines Mitglieds aus der bestehenden Tabelle `warns`.

    Schema laut Bestand:
      warns(guildID BIGINT, userID BIGINT, reason TEXT, warnID INT, PRIMARY KEY (guildID, userID, warnID))
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT warnID, reason FROM warns WHERE guildID=%s AND userID=%s ORDER BY warnID ASC",
                (guild_id, user_id),
            )
            rows = await cur.fetchall() or []
            return [
                {"warnId": int(warn_id), "reason": (reason or "")} for (warn_id, reason) in rows
            ]


async def fetch_all_warns(pool, guild_id: int) -> list[dict]:
    """Liest alle Verwarnungen einer Guild.

    Gibt Einträge als {userId, warnId, reason} zurück.
    Sortierung: userID ASC, warnID DESC ("neueste" pro User zuerst, soweit aus warnID ableitbar).
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT userID, warnID, reason FROM warns WHERE guildID=%s ORDER BY userID ASC, warnID DESC",
                (guild_id,),
            )
            rows = await cur.fetchall() or []
            return [
                {"userId": str(user_id), "warnId": int(warn_id), "reason": (reason or "")}
                for (user_id, warn_id, reason) in rows
            ]


async def delete_warns(pool, guild_id: int, user_id: int, warn_id: int | None = None) -> int:
    """Entfernt eine spezifische Verwarnung (warn_id) oder alle eines Users in einer Guild.
    Gibt die Anzahl gelöschter Reihen zurück.
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Transaktion für Konsistenz
            try:
                await conn.begin()
                if warn_id is None:
                    await cur.execute(
                        "DELETE FROM warns WHERE guildID=%s AND userID=%s",
                        (guild_id, user_id),
                    )
                else:
                    await cur.execute(
                        "DELETE FROM warns WHERE guildID=%s AND userID=%s AND warnID=%s",
                        (guild_id, user_id, warn_id),
                    )
                affected = cur.rowcount or 0
                await conn.commit()
                return int(affected)
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise


async def delete_guild_warns(pool, guild_id: int) -> int:
    """Entfernt alle Verwarnungen einer Guild. Gibt Anzahl gelöschter Reihen zurück."""
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()
                await cur.execute(
                    "DELETE FROM warns WHERE guildID=%s",
                    (guild_id,),
                )
                affected = cur.rowcount or 0
                await conn.commit()
                return int(affected)
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise


# -----------------------------
# AUTOMOD KONFIGURATION
# -----------------------------


async def load_automod_config(pool, guild_id: int) -> dict:
    """Lädt die vollständige AutoMod-Konfiguration aus den bestehenden Tabellen.

    Tabellen gemäß Bestandscode:
      - automod(guildID, warns, action, timeout_seconds)
      - capslock(guildID, percent[, status])  -- 'status' wird defensiv gelesen
      - blacklist_settings(serverID, status)
      - blacklist_words(serverID, word)
    """
    rules: list[dict[str, Any]] = []
    caps_percent: int | None = None
    caps_enabled: bool = False
    bl_enabled: bool = False
    bl_words: list[str] = []

    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Warn-Regeln
            await cur.execute(
                "SELECT warns, action, timeout_seconds FROM automod WHERE guildID=%s ORDER BY warns ASC",
                (guild_id,),
            )
            rules = [
                {"warns": int(w), "action": str(a), "timeout_seconds": (int(t) if t is not None else None)}
                for (w, a, t) in (await cur.fetchall() or [])
            ]

            # Capslock
            try:
                await cur.execute(
                    "SELECT percent, status FROM capslock WHERE guildID=%s",
                    (guild_id,),
                )
                row = await cur.fetchone()
                if row:
                    caps_percent = int(row[0]) if row[0] is not None else None
                    caps_enabled = bool(row[1]) if len(row) > 1 else False
            except Exception:
                # Fallback auf alte Struktur ohne 'status'
                await cur.execute(
                    "SELECT percent FROM capslock WHERE guildID=%s",
                    (guild_id,),
                )
                row = await cur.fetchone()
                if row:
                    caps_percent = int(row[0]) if row[0] is not None else None
                    caps_enabled = False

            # Blacklist Settings
            try:
                await cur.execute(
                    "SELECT status FROM blacklist_settings WHERE serverID=%s",
                    (guild_id,),
                )
                row = await cur.fetchone()
                bl_enabled = bool(row[0]) if row else False
            except Exception:
                bl_enabled = False

            # Blacklist Wörter
            try:
                await cur.execute(
                    "SELECT word FROM blacklist_words WHERE serverID=%s",
                    (guild_id,),
                )
                bl_words = [str(w or "") for (w,) in (await cur.fetchall() or [])]
            except Exception:
                bl_words = []

    return {
        "rules": rules,
        "capslock": {"percent": caps_percent, "enabled": caps_enabled},
        "blacklist": {"enabled": bl_enabled, "words": bl_words},
    }


async def save_automod_config(
    pool,
    guild_id: int,
    *,
    rules: Iterable[dict] | None,
    capslock: dict | None,
    blacklist: dict | None,
) -> None:
    """Speichert die AutoMod-Konfiguration transaktional.

    - Regeln werden für die Guild vollständig ersetzt (DELETE + INSERT).
    - Capslock wird upserted (defensiv auch ohne 'status').
    - Blacklist-Status wird upserted, Wörter werden vollständig ersetzt.
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()

                # Regeln
                if rules is not None:
                    await cur.execute("DELETE FROM automod WHERE guildID=%s", (guild_id,))
                    for r in rules:
                        w = int(r.get("warns"))
                        a = str(r.get("action"))
                        t = r.get("timeout_seconds")
                        await cur.execute(
                            "INSERT INTO automod (guildID, warns, action, timeout_seconds) VALUES (%s, %s, %s, %s)",
                            (guild_id, w, a, (int(t) if t is not None else None)),
                        )

                # Capslock
                if capslock is not None:
                    percent = capslock.get("percent")
                    enabled = capslock.get("enabled")
                    # Prüfe, ob Spalte 'status' existiert – wir versuchen erst, mit status zu upserten
                    try:
                        # Lösche existierenden Eintrag und schreibe neu (kompatibler als ON DUPLICATE)
                        await cur.execute("DELETE FROM capslock WHERE guildID=%s", (guild_id,))
                        await cur.execute(
                            "INSERT INTO capslock (guildID, percent, status) VALUES (%s, %s, %s)",
                            (guild_id, int(percent), 1 if enabled else 0),
                        )
                    except Exception:
                        # Fallback ohne 'status'
                        await cur.execute("DELETE FROM capslock WHERE guildID=%s", (guild_id,))
                        await cur.execute(
                            "INSERT INTO capslock (guildID, percent) VALUES (%s, %s)",
                            (guild_id, int(percent)),
                        )

                # Blacklist
                if blacklist is not None:
                    enabled = 1 if bool(blacklist.get("enabled", False)) else 0
                    words = [str(w).strip() for w in (blacklist.get("words") or []) if str(w).strip()]
                    # Einstellungen upserten
                    try:
                        await cur.execute("DELETE FROM blacklist_settings WHERE serverID=%s", (guild_id,))
                        await cur.execute(
                            "INSERT INTO blacklist_settings (serverID, status) VALUES (%s, %s)",
                            (guild_id, enabled),
                        )
                    except Exception:
                        # Falls Tabelle nicht existiert, ignorieren – Wörter werden dennoch gespeichert, wenn möglich
                        pass

                    # Wörter ersetzen
                    try:
                        await cur.execute("DELETE FROM blacklist_words WHERE serverID=%s", (guild_id,))
                        for w in words:
                            await cur.execute(
                                "INSERT INTO blacklist_words (serverID, word) VALUES (%s, %s)",
                                (guild_id, w),
                            )
                    except Exception:
                        # Tabelle evtl. nicht vorhanden – stiller Fallback
                        pass

                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise


# -----------------------------
# BLACKLIST – DEDIZIERTE HILFSFUNKTIONEN
# -----------------------------


async def get_blacklist(pool, guild_id: int) -> dict:
    """Liest Blacklist-Status und -Wörter eines Servers.

    Rückgabeform:
      {"enabled": bool, "words": [str, ...]}
    """
    enabled = False
    words: list[str] = []
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await cur.execute(
                    "SELECT status FROM blacklist_settings WHERE serverID=%s",
                    (guild_id,),
                )
                row = await cur.fetchone()
                enabled = bool(row[0]) if row else False
            except Exception:
                enabled = False

            try:
                await cur.execute(
                    "SELECT word FROM blacklist_words WHERE serverID=%s",
                    (guild_id,),
                )
                words = [str(w or "") for (w,) in (await cur.fetchall() or [])]
            except Exception:
                words = []

    return {"enabled": enabled, "words": words}


async def set_blacklist_status(pool, guild_id: int, status: int) -> int:
    """Setzt den Aktivierungsstatus (0/1) ohne die Wörter zu verändern.

    Gibt den gespeicherten Status (0/1) zurück.
    """
    value = 1 if int(status) == 1 else 0
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()
                await cur.execute(
                    "DELETE FROM blacklist_settings WHERE serverID=%s",
                    (guild_id,),
                )
                await cur.execute(
                    "INSERT INTO blacklist_settings (serverID, status) VALUES (%s,%s)",
                    (guild_id, value),
                )
                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise
    return value


async def add_blacklist_words(pool, guild_id: int, words: Iterable[str]) -> int:
    """Fügt mehrere Wörter dedupliziert hinzu. Rückgabe: Anzahl neu eingefügter Wörter."""
    # Vorbereiten und filtern
    cleaned: list[str] = []
    seen = set()
    for w in words or []:
        s = str(w).strip()
        if not s:
            continue
        if len(s) > 255:
            s = s[:255]
        if s.lower() in seen:
            continue
        seen.add(s.lower())
        cleaned.append(s)

    if not cleaned:
        return 0

    inserted = 0
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()
                # Existierende Wörter laden, um Duplikate (case-insensitive) zu vermeiden
                await cur.execute(
                    "SELECT word FROM blacklist_words WHERE serverID=%s",
                    (guild_id,),
                )
                existing = {str(w or "").lower() for (w,) in (await cur.fetchall() or [])}

                for s in cleaned:
                    if s.lower() in existing:
                        continue
                    await cur.execute(
                        "INSERT INTO blacklist_words (serverID, word) VALUES (%s,%s)",
                        (guild_id, s),
                    )
                    inserted += 1

                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise

    return inserted


async def remove_blacklist_words(pool, guild_id: int, words: Iterable[str]) -> int:
    """Entfernt mehrere Wörter (case-insensitive). Rückgabe: Anzahl gelöschter Reihen."""
    cleaned = {str(w).strip().lower() for w in (words or []) if str(w).strip()}
    if not cleaned:
        return 0

    deleted = 0
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()
                # Hole aktuelle Wörter inkl. ihrer originalen Schreibweise
                await cur.execute(
                    "SELECT word FROM blacklist_words WHERE serverID=%s",
                    (guild_id,),
                )
                current = [str(w or "") for (w,) in (await cur.fetchall() or [])]
                to_delete = [w for w in current if w.lower() in cleaned]

                for s in to_delete:
                    await cur.execute(
                        "DELETE FROM blacklist_words WHERE serverID=%s AND word=%s",
                        (guild_id, s),
                    )
                    deleted += cur.rowcount or 0

                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise

    return int(deleted)


# -----------------------------
# MODLOG KONFIGURATION
# -----------------------------


async def get_modlog_config(pool, guild_id: int) -> dict:
    """Lädt Modlog-Konfiguration.

    Rückgabe:
      { 'channel_id': int|None, 'status': int }  # status: 0/1
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # status seit Dezember 2026: Falls Spalte fehlt/NULL, als 1 interpretieren
            await cur.execute(
                "SELECT channelID, COALESCE(status, 1) FROM modlog WHERE serverID=%s LIMIT 1",
                (guild_id,),
            )
            row = await cur.fetchone()
            if not row:
                return {"channel_id": None, "status": 1}
            ch_id = int(row[0]) if row[0] is not None else None
            status = int(row[1]) if row[1] is not None else 1
            return {"channel_id": ch_id, "status":  status}


async def set_modlog_config(pool, guild_id: int, channel_id: int | None, status: int | None = None) -> None:
    """Speichert Modlog-Konfiguration. Überschreibt komplette Zeile (DELETE+INSERT)."""
    st = 1 if status is None else (1 if int(status) != 0 else 0)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            try:
                await conn.begin()
                await cur.execute("DELETE FROM modlog WHERE serverID=%s", (guild_id,))
                if channel_id is not None:
                    await cur.execute(
                        "INSERT INTO modlog (serverID, channelID, status) VALUES (%s, %s, %s)",
                        (guild_id, channel_id, st),
                    )
                else:
                    # Wenn kein Channel gesetzt, aber Status explizit 0/1 übergeben wurde,
                    # legen wir dennoch einen Eintrag an, damit das Flag greift.
                    await cur.execute(
                        "INSERT INTO modlog (serverID, channelID, status) VALUES (%s, NULL, %s)",
                        (guild_id, st),
                    )
                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise

# Rückwärtskompatible Wrapper
async def get_modlog_channel(pool, guild_id: int) -> int | None:
    cfg = await get_modlog_config(pool, guild_id)
    return cfg.get("channel_id")

async def set_modlog_channel(pool, guild_id: int, channel_id: int | None) -> None:
    await set_modlog_config(pool, guild_id, channel_id, None)
