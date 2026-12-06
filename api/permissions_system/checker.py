from __future__ import annotations
from datetime import datetime, timezone
from typing import Tuple, Dict, Any

from api.guild_state import guild_state_store
from .config import get_module_config, MODULES
from .schemas import SummaryItem, SummaryResponse, DetailsResponse, CheckItem


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _get_guild_snapshot(guild_id: int) -> Tuple[dict | None, dict]:
    guilds = guild_state_store.get_guilds_ref()
    meta = guild_state_store.get_sync_status()
    return guilds.get(guild_id), meta


def _aggregate_bot_role_bits(guild: Dict[str, Any]) -> Tuple[int | None, Dict[str, Any]]:
    """Aggregiert die Guild-Permissions des Bot-Mitglieds aus den Rollen (+@everyone).

    Anforderungen:
    - Nur Rollen des Bot-Mitglieds berücksichtigen (+ @everyone Rolle)
    - Rollen-Bitfelder aus `roles[].permissions_value` OR-verknüpfen
    - Administrator ergibt sich aus den aggregierten Bits
    - Liefert zusätzlich Diagnosedaten (z. B. genutzte Rollen-IDs)

    Rückgabe:
      (bits | None, diag)
      None → erforderliche Daten fehlen (roles oder me.roles oder permissions_value)
    """
    if not isinstance(guild, dict):
        return None, {"reason": "not_a_dict"}
    me = guild.get("me") or {}
    roles = guild.get("roles") or []
    if not roles or not isinstance(roles, list):
        return None, {"reason": "no_roles_list"}
    me_roles = me.get("roles") or []
    if not isinstance(me_roles, list):
        return None, {"reason": "no_me_roles"}

    # Ermittele @everyone Rolle: bevorzugt id == guild.id; Fallback name == "@everyone"
    guild_id_str = str(guild.get("id")) if guild.get("id") is not None else None
    everyone_id: str | None = None
    for r in roles:
        rid = str(r.get("id")) if r.get("id") is not None else None
        if rid and guild_id_str and rid == guild_id_str:
            everyone_id = rid
            break
    if everyone_id is None:
        for r in roles:
            nm = r.get("name")
            if isinstance(nm, str) and nm == "@everyone":
                rid = str(r.get("id")) if r.get("id") is not None else None
                if rid:
                    everyone_id = rid
                    break

    # Zu berücksichtigende Rollen-IDs: @everyone + alle Bot-Rollen (ohne Duplikate)
    considered_role_ids: list[str] = []
    seen: set[str] = set()
    if everyone_id:
        considered_role_ids.append(everyone_id)
        seen.add(everyone_id)
    # Nur tatsächliche Bot-Rollen hinzufügen; @everyone doppelt vermeiden
    for rid in me_roles:
        if rid is None:
            continue
        srid = str(rid)
        if srid in seen:
            continue
        considered_role_ids.append(srid)
        seen.add(srid)

    # Map: RolleID -> permissions_value (int)
    by_id: Dict[str, int] = {}
    for r in roles:
        rid = str(r.get("id")) if r.get("id") is not None else None
        if not rid:
            continue
        pv = r.get("permissions_value")
        if isinstance(pv, int):
            by_id[rid] = pv

    if not considered_role_ids:
        return None, {"reason": "no_considered_roles"}

    agg = 0
    have_any = False
    for rid in considered_role_ids:
        if rid in by_id:
            agg |= int(by_id[rid])
            have_any = True

    if not have_any:
        # Keine der relevanten Rollen trägt ein numerisches Bitfeld
        return None, {"reason": "no_permissions_value_for_roles", "considered": considered_role_ids}

    return agg, {"considered": considered_role_ids}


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

    # Rollenbasierte Aggregation der Bot-Guild-Permissions (+@everyone)
    agg_bits, diag = _aggregate_bot_role_bits(guild)
    if agg_bits is None:
        return None, "upstream_unavailable"

    # Validierung gegen vom Bot gemeldete effektive Bits (falls vorhanden)
    me = (guild.get("me") if isinstance(guild, dict) else None)
    me_bits_ok = isinstance(me, dict) and isinstance(me.get("permissions"), int)
    bot_perms_bits = int(agg_bits)
    if me_bits_ok:
        me_bits = int(me.get("permissions", 0))
        if me_bits != bot_perms_bits:
            # Inkonsistente Datenlage → klarer Zustand, keine Fortsetzung der Modulprüfung
            return None, "permission_data_inconsistent"

    has_admin = bool(bot_perms_bits & (1 << 3))  # Discord ADMINISTRATOR = 1<<3

    for module_id, cfg in MODULES.items():
        missing: list[str] = []
        if not has_admin:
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

    # Rollenbasierte Bits ermitteln; fehlende Rollendaten → 424 statt falscher Ergebnisse
    agg_bits, _ = _aggregate_bot_role_bits(guild)
    if agg_bits is None:
        return None, "upstream_unavailable", 424
    # Konsistenzprüfung gegen gemeldete me.permissions
    me = (guild.get("me") if isinstance(guild, dict) else None)
    me_bits_ok = isinstance(me, dict) and isinstance(me.get("permissions"), int)
    if me_bits_ok and int(me.get("permissions", 0)) != int(agg_bits):
        return None, "permission_data_inconsistent", 424
    bot_perms_bits = int(agg_bits)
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

    if missing_required:
        status = "error"
    else:
        status = "warning" if any(not c.present and c.required == "optional" for c in checks) else "ok"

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
        affectedResources=(
            [] if has_admin else (_compute_channel_affects(guild, cfg, bot_perms_bits) if isinstance(guild, dict) else [])
        ),
    )
    # Rollenhierarchie-Prüfung (sofern Positionsdaten vorhanden). Administrator umgeht HIERARCHIE NICHT.
    try:
        if ("MANAGE_ROLES" in (cfg.required or [])) and isinstance(guild, dict):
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
    # Nur auswerten, wenn das Modul relevante Channels definiert – sonst keine pauschalen Channel-Warnungen
    if not getattr(cfg, "relevant_channels", None):
        return []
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
