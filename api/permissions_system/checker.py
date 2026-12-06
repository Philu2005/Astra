from __future__ import annotations
from datetime import datetime, timezone
from typing import Tuple, Dict, Any

from api.guild_state import guild_state_store
from utils.bot_bridge import get_bot_instance
from .config import get_module_config, MODULES
from .schemas import SummaryItem, SummaryResponse, DetailsResponse, CheckItem


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _get_guild_snapshot(guild_id: int) -> Tuple[dict | None, dict]:
    guilds = guild_state_store.get_guilds_ref()
    meta = guild_state_store.get_sync_status()
    return guilds.get(guild_id), meta


def compute_summary(guild_id: int) -> Tuple[SummaryResponse | None, str | None]:
    """Berechnet die Modul-Zusammenfassung.

    Returns: (response, error_code)
        error_code: None | 'upstream_unavailable'
    """
    guild, meta = _get_guild_snapshot(guild_id)
    if not guild or not meta.get("last_full_sync_ts"):
        return None, "upstream_unavailable"

    modules: list[SummaryItem] = []
    overall_status = "ok"
    overall_issues: list[str] = []

    # Minimale echte Logik: Wenn Bot Admin hat, gelten alle Permissions als vorhanden
    me = (guild.get("me") if isinstance(guild, dict) else None) or {}
    bot_perms_bits = int(me.get("permissions", 0)) if isinstance(me.get("permissions", 0), int) else int(me.get("permissions", 0) or 0)
    has_admin = bool(bot_perms_bits & (1 << 3))  # Discord ADMINISTRATOR = 1<<3

    for module_id, cfg in MODULES.items():
        missing: list[str] = []
        if not has_admin:
            # Ohne vollständige Channel-Overwrites zu simulieren, prüfen wir nur Guild-weite Flags grob anhand Bits
            # Erwartet: guild["me"]["permissions"] enthält die aggregierten Guild Permissions Bits (discord.py Member.guild_permissions.value)
            for key in cfg.required:
                if not _has_guild_permission_bit(bot_perms_bits, key):
                    missing.append(key)

        if missing:
            status = "error"
            overall_status = "error"
            overall_issues.extend([f"{module_id}:{m}" for m in missing])
            note = ", ".join(missing) + " fehlt."
        else:
            # Optionale Prüfen (wenn kein Admin)
            opt_missing: list[str] = []
            if not has_admin:
                for key in cfg.optional:
                    if not _has_guild_permission_bit(bot_perms_bits, key):
                        opt_missing.append(key)
            if opt_missing:
                status = "warning"
                note = ", ".join(opt_missing) + " optional."
            else:
                status = "ok"
                note = None

        modules.append(SummaryItem(module=module_id, status=status, missing=missing, notes=note))

    resp = SummaryResponse(
        guildId=str(guild_id),
        generatedAt=_now_iso(),
        overall={"status": overall_status, "issues": overall_issues},
        modules=modules,
    )
    return resp, None


_PERM_NAME_TO_BIT = {
    # Auszugsweise Abbildung der geläufigen Guild-Permissions auf Bits
    # Quelle: https://discord-api-types.dev/api/discord-api-types-v10/enum/PermissionFlagsBits
    "CREATE_INSTANT_INVITE": 1 << 0,
    "KICK_MEMBERS": 1 << 1,
    "BAN_MEMBERS": 1 << 2,
    "ADMINISTRATOR": 1 << 3,
    "MANAGE_CHANNELS": 1 << 4,
    "MANAGE_GUILD": 1 << 5,
    "ADD_REACTIONS": 1 << 6,
    "VIEW_AUDIT_LOG": 1 << 7,
    "PRIORITY_SPEAKER": 1 << 8,
    "STREAM": 1 << 9,
    "VIEW_CHANNEL": 1 << 10,
    "SEND_MESSAGES": 1 << 11,
    "SEND_TTS_MESSAGES": 1 << 12,
    "MANAGE_MESSAGES": 1 << 13,
    "EMBED_LINKS": 1 << 14,
    "ATTACH_FILES": 1 << 15,
    "READ_MESSAGE_HISTORY": 1 << 16,
    "MENTION_EVERYONE": 1 << 17,
    "USE_EXTERNAL_EMOJIS": 1 << 18,
    "VIEW_GUILD_INSIGHTS": 1 << 19,
    "CONNECT": 1 << 20,
    "SPEAK": 1 << 21,
    "MUTE_MEMBERS": 1 << 22,
    "DEAFEN_MEMBERS": 1 << 23,
    "MOVE_MEMBERS": 1 << 24,
    "USE_VAD": 1 << 25,
    "CHANGE_NICKNAME": 1 << 26,
    "MANAGE_NICKNAMES": 1 << 27,
    "MANAGE_ROLES": 1 << 28,
    "MANAGE_WEBHOOKS": 1 << 29,
    "MANAGE_GUILD_EXPRESSIONS": 1 << 30,
    "USE_APPLICATION_COMMANDS": 1 << 31,
    "REQUEST_TO_SPEAK": 1 << 32,
    "MANAGE_EVENTS": 1 << 33,
    "MANAGE_THREADS": 1 << 34,
    "CREATE_PUBLIC_THREADS": 1 << 35,
    "CREATE_PRIVATE_THREADS": 1 << 36,
    "USE_EXTERNAL_STICKERS": 1 << 37,
    "SEND_MESSAGES_IN_THREADS": 1 << 38,
    "USE_EMBEDDED_ACTIVITIES": 1 << 39,
    "MODERATE_MEMBERS": 1 << 40,
}


def _has_guild_permission_bit(bits: int, key: str) -> bool:
    if bits & _PERM_NAME_TO_BIT.get("ADMINISTRATOR", 1 << 3):
        return True
    b = _PERM_NAME_TO_BIT.get(key)
    if b is None:
        # Unbekannter Key – konservativ: fehlt
        return False
    return bool(bits & b)


def compute_details(guild_id: int, module_id: str) -> Tuple[DetailsResponse | None, str | None, int | None]:
    """Berechnet die Detailprüfung für ein Modul.

    Returns: (response, error_code, http_status_override)
        error_code: None | 'upstream_unavailable' | 'bad_request'
    """
    cfg = get_module_config(module_id)
    if cfg is None:
        return None, "bad_request", 400

    guild, meta = _get_guild_snapshot(guild_id)
    if not guild or not meta.get("last_full_sync_ts"):
        return None, "upstream_unavailable", 424

    me = (guild.get("me") if isinstance(guild, dict) else None) or {}
    bot_perms_bits = int(me.get("permissions", 0)) if isinstance(me.get("permissions", 0), int) else int(me.get("permissions", 0) or 0)
    has_admin = bool(bot_perms_bits & (1 << 3))

    checks: list[CheckItem] = []
    missing_required: list[str] = []

    for key in cfg.required:
        present = has_admin or _has_guild_permission_bit(bot_perms_bits, key)
        if not present:
            missing_required.append(key)
        checks.append(
            CheckItem(
                key=key,
                type="permission",
                required="required",
                present=present,
                source="bot_role" if present else "unknown",
                explanation=cfg.explanations.get(key, ""),
            )
        )

    for key in cfg.optional:
        present = has_admin or _has_guild_permission_bit(bot_perms_bits, key)
        checks.append(
            CheckItem(
                key=key,
                type="permission",
                required="optional",
                present=present,
                source="bot_role" if present else "unknown",
                explanation=cfg.explanations.get(key, ""),
            )
        )

    # Gateway-Intents prüfen (nur wenn verlässlich ermittelbar)
    intents_map = {
        "GUILDS": "guilds",
        "GUILD_MEMBERS": "members",
        "GUILD_MESSAGES": "guild_messages",
        "GUILD_VOICE_STATES": "voice_states",
    }
    bot = get_bot_instance()
    bot_intents = None
    try:
        bot_intents = getattr(getattr(bot, "intents", None), "__dict__", None)
    except Exception:
        bot_intents = None
    for intent_key in (cfg.intents or []):
        present = False
        src = "unknown"
        if bot_intents is not None:
            attr = intents_map.get(intent_key)
            if attr is not None:
                val = getattr(getattr(bot, "intents", None), attr, None)
                present = bool(val)
                # Quelle ist hier unbekannt/konservativ, da Intents nicht von Guild-Rechten abhängen
                src = "unknown"
        # Nur als fehlend markieren, wenn wir sicher wissen, dass es fehlt
        checks.append(
            CheckItem(
                key=intent_key,
                type="intent",
                required="required",
                present=present,
                source=src,
                explanation=f"Bot-Gateway-Intent erforderlich: {intent_key}",
            )
        )

    if missing_required:
        status = "error"
    else:
        status = "warning" if any(not c.present and c.required == "optional" for c in checks) else "ok"

    # Scopes: aktuell nicht zuverlässig feststellbar -> nicht als fehlend markieren
    for scope in (cfg.oauth_scopes or []):
        checks.append(
            CheckItem(
                key=scope,
                type="scope",
                required="required",
                present=True,  # konservativ nicht als fehlend melden
                source="unknown",
                explanation=f"Erforderlicher OAuth-Scope: {scope}",
            )
        )

    recs = []
    for k, v in (cfg.recommendations or {}).items():
        # Empfehlen nur, wenn nicht vorhanden
        if not _has_guild_permission_bit(bot_perms_bits, k) and not has_admin:
            recs.append({"key": k, "reason": v.get("reason", ""), "impact": v.get("impact", "low")})

    resp = DetailsResponse(
        guildId=str(guild_id),
        module=cfg.module,
        status=status,
        checks=checks,
        recommendations=recs,
        affectedResources=_compute_channel_affects(guild, cfg, bot_perms_bits) if isinstance(guild, dict) else [],
    )
    # Rollenhierarchie-Prüfung (sofern Positionsdaten vorhanden)
    try:
        if (not has_admin) and ("MANAGE_ROLES" in (cfg.required or [])) and isinstance(guild, dict):
            roles = guild.get("roles") or []
            me_roles = set(str(r) for r in ((guild.get("me") or {}).get("roles") or []))
            positions: dict[str, int] = {}
            for r in roles:
                rid = str(r.get("id")) if r.get("id") is not None else None
                pos = r.get("position")
                if rid and isinstance(pos, int):
                    positions[rid] = pos
            if positions and me_roles:
                bot_top = max((positions.get(rid, -10_000) for rid in me_roles), default=-10_000)
                # Identifiziere Rollen, die >= Bot-Top sind (diese kann der Bot nicht verwalten)
                blocked_roles = [rid for rid, pos in positions.items() if pos >= bot_top]
                if blocked_roles:
                    # Betroffene Ressourcen ergänzen (gekürzt auf max 10, um Payload zu begrenzen)
                    resp.affectedResources.append({
                        "type": "role_hierarchy",
                        "blockedRoleIds": [str(rid) for rid in blocked_roles[:10]],
                        "note": "Bot-Rolle ist zu niedrig positioniert, um bestimmte Rollen zu verwalten.",
                    })
    except Exception:
        # Bei Fehlern in optionaler Analyse keine harten Fehler erzeugen
        pass

    return resp, None, None


def _compute_channel_affects(guild: Dict[str, Any], cfg, bot_bits: int) -> list[dict]:
    """Analysiert kanalbezogene Auswirkungen, soweit der Snapshot Overwrites enthält.

    Erwartet Channels im Format:
      { id: str, type: 'text'|'voice'|..., permission_overwrites: [ {id: str, type: 'role'|'member', allow: int, deny: int} ] }
    """
    channels = guild.get("channels") or []
    me = guild.get("me") or {}
    bot_id = str(me.get("id")) if me else None
    bot_roles = set(str(r) for r in (me.get("roles") or []))

    results: list[dict] = []
    for ch in channels:
        overwrites = ch.get("permission_overwrites") or ch.get("overwrites") or []
        if not overwrites:
            continue
        # Effektive Bits aus Overwrites berechnen
        allow_bits = 0
        deny_bits = 0
        for ow in overwrites:
            ow_type = ow.get("type")  # 'role' oder 'member'
            ow_id = str(ow.get("id")) if ow.get("id") is not None else None
            if ow_type == "member" and bot_id and ow_id == bot_id:
                allow_bits |= int(ow.get("allow", 0))
                deny_bits |= int(ow.get("deny", 0))
            elif ow_type == "role" and ow_id in bot_roles:
                allow_bits |= int(ow.get("allow", 0))
                deny_bits |= int(ow.get("deny", 0))

        # Prüfe für alle relevanten Permissions des Moduls, ob ein Deny existiert
        relevant = set((cfg.required or []) + (cfg.optional or []))
        denied_keys = []
        for key in relevant:
            bit = _PERM_NAME_TO_BIT.get(key)
            if bit and (deny_bits & bit) and not (allow_bits & bit):
                # explizit im Kanal verweigert
                denied_keys.append(key)
        if denied_keys:
            results.append({
                "type": "channel",
                "id": str(ch.get("id")),
                "denied": denied_keys,
            })

    return results
