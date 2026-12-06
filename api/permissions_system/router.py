from __future__ import annotations

import os
from urllib.parse import urlencode
from flask import Blueprint, jsonify, request

from api.auth import require_service_auth
from api.db import api_db
from .checker import compute_summary, compute_details, _PERM_NAME_TO_BIT
from .config import get_module_config, ALLOWED_PERMISSIONS
from .schemas import asdict_dataclass
from . import audit as audit_repo


perms_bp = Blueprint("permissions_api", __name__)

_SUMMARY_CACHE: dict[int, tuple[dict, float]] = {}
_SUMMARY_TTL_SECONDS = 90.0


def _error(status: int, code: str):
    return jsonify({"error": code}), status


def invalidate_summary_cache(guild_id: int | None = None) -> None:
    """Invalidiert den Summary-Cache.

    - guild_id == None: leert den kompletten Cache
    - ansonsten: entfernt nur den Eintrag der angegebenen Guild
    """
    try:
        if guild_id is None:
            _SUMMARY_CACHE.clear()
        else:
            _SUMMARY_CACHE.pop(int(guild_id), None)
    except Exception:
        # Cache-Invalidierung darf niemals Fehler nach außen propagieren
        pass


@perms_bp.route("/api/servers/<int:guild_id>/permissions/summary", methods=["GET"]) 
@require_service_auth
def permissions_summary(guild_id: int):
    # Cache prüfen
    import time as _t
    now = _t.time()
    force = request.args.get("force") in ("1", "true", "yes")
    entry = _SUMMARY_CACHE.get(guild_id)
    if not force and entry and (now - entry[1]) < _SUMMARY_TTL_SECONDS:
        return jsonify(entry[0])

    resp, err = compute_summary(guild_id)
    if err == "upstream_unavailable":
        return _error(424, "upstream_unavailable")
    if err == "permission_data_inconsistent":
        return _error(424, "permission_data_inconsistent")
    if resp is None:
        return _error(404, "not_found")
    # Serialisieren
    data = asdict_dataclass(resp)
    # modules: dataclasses zu Dicts wandeln
    data["modules"] = [asdict_dataclass(m) for m in resp.modules]
    _SUMMARY_CACHE[guild_id] = (data, now)
    return jsonify(data)


@perms_bp.route("/api/servers/<int:guild_id>/permissions/details", methods=["GET"]) 
@require_service_auth
def permissions_details(guild_id: int):
    module_id = request.args.get("module", "").strip()
    if not module_id:
        return _error(400, "bad_request")

    resp, err, http = compute_details(guild_id, module_id)
    if err == "bad_request":
        return _error(http or 400, "bad_request")
    if err == "upstream_unavailable":
        return _error(http or 424, "upstream_unavailable")
    if err == "permission_data_inconsistent":
        return _error(http or 424, "permission_data_inconsistent")
    if resp is None:
        return _error(404, "not_found")

    data = asdict_dataclass(resp)
    data["checks"] = [asdict_dataclass(c) for c in resp.checks]
    return jsonify(data)


@perms_bp.route("/api/servers/<int:guild_id>/permissions/audit", methods=["GET"]) 
@require_service_auth
def permissions_audit(guild_id: int):
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        return _error(400, "bad_request")
    cursor_raw = request.args.get("cursor")
    try:
        cursor = int(cursor_raw.replace("evt_", "")) if cursor_raw else None
    except Exception:
        cursor = None

    pool = api_db.get_pool()
    if not pool:
        return _error(424, "upstream_unavailable")

    items, next_cursor = api_db.run_coro(audit_repo.list_events(pool, guild_id, limit=limit, cursor=cursor), timeout=6.0)
    return jsonify({
        "guildId": str(guild_id),
        "items": items,
        "nextCursor": (f"evt_{next_cursor}" if next_cursor else None),
    })


def _build_permissions_mask(keys: list[str]) -> int:
    mask = 0
    for k in keys:
        b = _PERM_NAME_TO_BIT.get(k)
        if b:
            mask |= b
    return mask


@perms_bp.route("/api/servers/<int:guild_id>/permissions/fix", methods=["POST"]) 
@require_service_auth
def permissions_fix(guild_id: int):
    body = request.get_json(silent=True) or {}
    module_id = str(body.get("module", "")).strip()
    missing = list(body.get("missing") or [])
    preferred = list(body.get("preferred") or [])
    requester_id_raw = body.get("requesterId") or body.get("userId")

    cfg = get_module_config(module_id)
    if not cfg:
        return _error(400, "bad_request")

    # Validierung der gewünschten Keys gegen Allowlist
    def _valid(keys):
        return [k for k in keys if k in ALLOWED_PERMISSIONS]

    missing = _valid(missing)
    preferred = [k for k in _valid(preferred) if k in (cfg.optional or [])]

    # Nur tatsächlich fehlende Berechtigungen berücksichtigen –
    # Da die Detailprüfung Kanäle noch nicht fein auflöst, konzentrieren wir uns hier auf Guild-Permissions.
    details, err, _ = compute_details(guild_id, module_id)
    if err:
        return _error(424, "upstream_unavailable")
    actually_missing = {c.key for c in details.checks if (c.required == "required" and not c.present)}

    request_keys = [k for k in missing if k in actually_missing]
    if preferred:
        # optionale nur, wenn explizit angefordert
        request_keys += [k for k in preferred if not any((c.key == k and c.present) for c in details.checks)]

    # Minimale Bitmaske
    perm_mask = _build_permissions_mask(sorted(set(request_keys)))

    # Invite-URL zusammenstellen
    client_id = os.getenv("ASTRA_DISCORD_CLIENT_ID") or os.getenv("DISCORD_CLIENT_ID") or os.getenv("APPLICATION_ID")
    if not client_id:
        # Fallback: keine Secrets/IDs ins Frontend leaken -> 424
        return _error(424, "upstream_unavailable")

    # Rechteprüfung des anfragenden Nutzers (optional)
    # Hinweis: Bei fehlenden Rechten für kritische Änderungen geben wir 409 owner_required zurück.
    if requester_id_raw is not None:
        try:
            from api.guild_state import guild_state_store
            from api.permissions import check_user_guild_permissions, validate_user_id
            gid = int(guild_id)
            rid = validate_user_id(requester_id_raw)
            if rid is None:
                return _error(400, "bad_request")
            guilds = guild_state_store.get_guilds_ref()
            g = guilds.get(gid)
            if not g:
                return _error(424, "upstream_unavailable")
            perms = check_user_guild_permissions(None, g, rid, allow_api_fetch=False)
            if perms is None:
                return _error(403, "forbidden")
            # Wenn nötige Änderungen typischerweise Owner/Admin erfordern und der Nutzer kein owner ist -> 409
            critical = any(k in ("ADMINISTRATOR", "MANAGE_GUILD", "MANAGE_ROLES") for k in request_keys)
            if critical and not perms.get("owner") and not perms["permissions"].get("administrator") and not perms["permissions"].get("manage_guild"):
                return _error(409, "owner_required")
        except Exception:
            # Sicherheitshalber keine Details leaken
            return _error(424, "upstream_unavailable")

    params = {
        "client_id": str(client_id),
        "scope": "bot applications.commands",
        "permissions": str(perm_mask),
    }
    invite_url = f"https://discord.com/api/oauth2/authorize?{urlencode(params)}"

    steps = [
        {"type": "open-url", "label": "Discord öffnen", "href": invite_url},
    ]
    # Ergänze Hinweis zur Rollen-Hierarchie bei Rollen-bezogenen Modulen oder MANAGE_ROLES
    if module_id in ("roles", "moderation") or "MANAGE_ROLES" in request_keys:
        steps.append({"type": "instruction", "label": "Bot-Rolle oberhalb relevanter Rollen platzieren"})

    return jsonify({
        "guildId": str(guild_id),
        "module": module_id,
        "inviteUrl": invite_url,
        "steps": steps,
        "postChecks": sorted(set(request_keys)),
    })
