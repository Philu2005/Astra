import logging
import time
import asyncio
from collections import deque
from functools import wraps
from threading import RLock
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone, timedelta
from flask import Blueprint, jsonify, request, current_app, send_file
import json
from io import BytesIO
import discord
from api.auth import require_service_auth, get_expected_api_key
from api.db import api_db
from api.permissions import validate_user_id, check_user_guild_permissions
from api.serializers import serialize_guild_summary, serialize_guild_detail, serialize_role
from api.heartbeat import heartbeat_state, derive_bot_status
from api.guild_state import guild_state_store
from cogs.ticket import api_publish_ticket_panel, api_update_ticket_panel
from utils.bot_bridge import submit_bot_task, get_bot_instance
import os
import requests
import base64
import imghdr
import mimetypes
from api.moderation_services import (
    fetch_warns as svc_fetch_warns,
    fetch_all_warns as svc_fetch_all_warns,
    delete_warns as svc_delete_warns,
    delete_guild_warns as svc_delete_guild_warns,
    load_automod_config as svc_load_automod,
    save_automod_config as svc_save_automod,
    get_modlog_config as svc_get_modlog_cfg,
    set_modlog_config as svc_set_modlog_cfg,
    get_blacklist as svc_get_blacklist,
    set_blacklist_status as svc_set_blacklist_status,
    add_blacklist_words as svc_add_blacklist_words,
    remove_blacklist_words as svc_remove_blacklist_words,
)
from api.role_services import (
    load_autorole_config as svc_load_autorole,
    save_autorole_config as svc_save_autorole,
)
from api.reactionrole_services import (
    fetch_rr_panels as svc_rr_list,
    fetch_rr_panel_detail as svc_rr_detail,
    insert_rr_panel as svc_rr_insert,
    delete_rr_panel as svc_rr_delete,
    update_rr_meta as svc_rr_update_meta,
    replace_rr_entries as svc_rr_replace_entries,
    update_rr_message_channel as svc_rr_update_msg_ch,
)
from api.personalization_services import (
    load_personalization as svc_load_pers,
    save_nickname as svc_save_name,
    save_avatar_path as svc_save_avatar,
    save_banner_path as svc_save_banner,
    reset_personalization as svc_reset_pers,
)
from api.upload_utils import safe_save_guild_image, safe_delete_file, MAX_IMAGE_BYTES, ALLOWED_IMG_TYPES
from api.message_services import (
    load_welcome_config as svc_load_welcome,
    save_welcome_config as svc_save_welcome,
    delete_welcome_config as svc_delete_welcome,
    load_leave_config as svc_load_leave,
    save_leave_config as svc_save_leave,
    delete_leave_config as svc_delete_leave,
)

# =============================
#   Guild-Mitgliedschaft (intern)
# =============================

logger = logging.getLogger("astra.api.routes")


def _parse_unix_timestamp(value) -> int:
    """Akzeptiert Unix-Sekunden oder ISO-8601-Datumswerte und liefert Unix-Sekunden."""
    if value is None or isinstance(value, bool):
        raise ValueError("Missing or invalid timestamp")

    if isinstance(value, (int, float)):
        timestamp = int(value)
    else:
        raw = str(value).strip()
        if not raw:
            raise ValueError("Empty timestamp")

        # Bereits als Unix-Zeitstempel übergeben
        try:
            timestamp = int(raw)
        except ValueError:
            # ISO-8601, z. B. 2026-12-26T18:00:00.000Z
            iso_value = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            parsed = datetime.fromisoformat(iso_value)
            # Naive Werte werden deterministisch als UTC interpretiert.
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            timestamp = int(parsed.timestamp())

    if timestamp <= 0:
        raise ValueError("Timestamp must be positive")
    return timestamp

# Interner Zustand für Heartbeat-Logging (Zustandswechsel/Rate-Limit)
_last_ready_state: bool | None = None
_last_ready_reason: str | None = None
_last_heartbeat_log_ts: float = 0.0
_HEARTBEAT_LOG_MIN_INTERVAL = 10.0  # Sekunden, um Logflut zu vermeiden

api_bp = Blueprint("internal_api", __name__)


# Hinweis: Standard‑Emoji‑Bereitstellung (Unicode/CLDR) wurde aus der internen API entfernt.
# Das Dashboard liefert künftig Standard‑Emojis eigenständig.


def is_bot_ready() -> bool:
    """Prüft, ob ein verwertbarer Guild-Snapshot vorhanden und aktuell ist."""
    ready, _reason, _ = _is_bot_ready_detailed()
    return ready


def _is_bot_ready_detailed() -> tuple[bool, str, dict]:
    """Liefert detailliertere Readiness-Infos für internes Logging.

    Returns:
        (ready, reason, meta)
        reason: 'ok' | 'snapshot_missing' | 'snapshot_stale'
        meta: { 'last_full_sync_ts': float|None, 'age': float|None, 'max_age': float }
    """
    status = guild_state_store.get_sync_status()
    full_sync_ts = status.get("last_full_sync_ts")
    max_age = float(current_app.config.get("GUILD_SNAPSHOT_STALE_AFTER_SECONDS", 120))

    now = time.time()
    if full_sync_ts is None:
        return False, "snapshot_missing", {
            "last_full_sync_ts": None,
            "age": None,
            "max_age": max_age,
        }
    age = now - full_sync_ts
    if age > max_age:
        return False, "snapshot_stale", {
            "last_full_sync_ts": full_sync_ts,
            "age": age,
            "max_age": max_age,
        }
    return True, "ok", {
        "last_full_sync_ts": full_sync_ts,
        "age": age,
        "max_age": max_age,
    }


def get_guild_cache() -> dict:
    """Gibt den synchronisierten Guild-Cache zurück.
    Gibt eine Referenz auf das interne Dict zurück, um Deepcopy-Overhead zu vermeiden.
    Da der Store atomar ersetzt, ist dies für Lesezugriffe thread-sicher.
    """
    return guild_state_store.get_guilds_ref()


def get_guild_cache_lock():
    """Kompatibilitäts-Stub: Lock wird intern im Store verwaltet."""
    return None


def _detect_image_mime(data: bytes | None) -> str | None:
    """Ermittelt den MIME-Type eines Bildes aus Bytes.
    Unterstützt png, jpeg, gif, webp. Gibt None zurück, wenn nicht ermittelbar.
    """
    if not data:
        return None
    try:
        kind = imghdr.what(None, h=data)
        if kind == "jpg":
            kind = "jpeg"
        if kind in {"png", "jpeg", "gif", "webp"}:
            return f"image/{kind}"
        return None
    except Exception:
        return None


def _is_test_no_discord() -> bool:
    """Prüft, ob Testmodus aktiv ist, der alle Discord‑Requests unterdrückt.
    Gesteuert per Env-Var ASTRA_TEST_NO_DISCORD in API-Prozess.
    """
    try:
        val = os.getenv("ASTRA_TEST_NO_DISCORD", "").strip().lower()
        return val in {"1", "true", "yes", "on"}
    except Exception:
        return False


def _validate_member_payload(member: dict) -> bool:
    if not isinstance(member, dict):
        return False
    member_id = validate_user_id(member.get("id"))
    if member_id is None:
        return False
    permissions = member.get("permissions")
    if not isinstance(permissions, dict):
        return False
    for key in ("administrator", "manage_guild"):
        if not isinstance(permissions.get(key), bool):
            return False
    return True


def _validate_role_payload(role: dict) -> bool:
    if not isinstance(role, dict):
        return False
    role_id = validate_user_id(role.get("id"))
    if role_id is None:
        return False
    name = role.get("name")
    if not isinstance(name, str):
        return False
    permissions = role.get("permissions")
    if permissions is not None and not isinstance(permissions, dict):
        return False
    return True


def _validate_channel_payload(channel: dict) -> bool:
    if not isinstance(channel, dict):
        return False
    channel_id = validate_user_id(channel.get("id"))
    if channel_id is None:
        return False
    if not isinstance(channel.get("name", ""), str):
        return False
    if not isinstance(channel.get("type", ""), str):
        return False
    return True


# =============================
#   Einheitliche Fehlerantwort
# =============================

def _api_error(http_status: int, code: str, message: str | None = None):
    """Erzeugt eine generische Fehlerrückgabe ohne interne Details.

    code: stabiler, maschinenlesbarer Fehlercode (z. B. 'permission_denied').
    message: optionale generische Beschreibung für Menschen.
    """
    payload = {"success": False, "code": code}
    if message:
        payload["error"] = message
    return jsonify(payload), http_status


def _membership_data_state() -> tuple[bool, str, dict]:
    """Bewertet, ob der Guild-Snapshot verfügbar und frisch ist.

    Returns (available, reason, meta)
    - available: True, wenn ein vollständiger Snapshot vorhanden und nicht veraltet ist
    - reason: "ok" | "snapshot_missing" | "snapshot_stale"
    - meta: { last_full_sync_ts, age, max_age }
    """
    status = guild_state_store.get_sync_status()
    full_sync_ts = status.get("last_full_sync_ts")
    max_age = float(current_app.config.get("GUILD_SNAPSHOT_STALE_AFTER_SECONDS", 120))
    now = time.time()
    if full_sync_ts is None:
        return False, "snapshot_missing", {
            "last_full_sync_ts": None,
            "age": None,
            "max_age": max_age,
        }
    age = now - float(full_sync_ts)
    if age > max_age:
        return False, "snapshot_stale", {
            "last_full_sync_ts": full_sync_ts,
            "age": age,
            "max_age": max_age,
        }
    return True, "ok", {
        "last_full_sync_ts": full_sync_ts,
        "age": age,
        "max_age": max_age,
    }


# =============================
#   Lokaler IPC-Client (Bot)
# =============================

def _ipc_base_url() -> str:
    host = os.environ.get("ASTRA_IPC_HOST", "127.0.0.1")
    port = int(os.environ.get("ASTRA_IPC_PORT", "8765"))
    return f"http://{host}:{port}"


def _ipc_headers() -> dict:
    key = os.environ.get("ASTRA_IPC_KEY", "")
    return {"X-Astra-IPC-Key": key} if key else {}


def _ipc_request(path: str, payload: dict, timeout: float = 6.0) -> tuple[int, dict]:
    url = _ipc_base_url() + path
    try:
        r = requests.post(url, json=payload, headers=_ipc_headers(), timeout=timeout)
        data = {}
        try:
            data = r.json()
        except Exception:
            data = {"success": False, "code": "bad_gateway"}
        return r.status_code, data
    except requests.Timeout:
        return 504, {"success": False, "code": "timeout"}
    except Exception:
        logger.exception("IPC request failed: %s", url)
        return 502, {"success": False, "code": "ipc_unavailable"}


# =============================
#       Einfaches Rate-Limit
# =============================

_RL_LOCK = RLock()
_RL_BUCKETS: dict[tuple[str, str], deque] = {}


def _rate_key(scope: str) -> tuple[str, str]:
    # Schlüsselelement: API-Schlüssel aus Authorization oder Fallback IP/Anon
    auth = request.headers.get("Authorization", "").strip()
    client = auth or (request.remote_addr or "anon")
    return (scope, client)


def rate_limit(scope: str, limit: int, per_seconds: int):
    """Einfacher in‑Memory Tokenbucket (Gleitfenster) pro (scope, client).

    Hinweis: Nur für den lokalen internen Service gedacht; kein externer DoS‑Schutz.
    """

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            now = time.time()
            key = _rate_key(scope)
            with _RL_LOCK:
                dq = _RL_BUCKETS.get(key)
                if dq is None:
                    dq = deque()
                    _RL_BUCKETS[key] = dq
                # Abgelaufene Einträge entfernen
                while dq and (now - dq[0]) > per_seconds:
                    dq.popleft()
                if len(dq) >= limit:
                    # Retry‑Hint minimal zurückgeben
                    return _api_error(429, "rate_limited", "Too many requests. Please retry later.")
                dq.append(now)
            return f(*args, **kwargs)

        return wrapper

    return decorator


# ==========================================
#      Idempotenz: Publish‑Guards/In‑Memory
# ==========================================

_PUBLISH_LOCK = RLock()
_PUBLISH_STATE: dict[tuple[int, int], dict] = {}


def _get_publish_state_key(guild_id: int, channel_id: int) -> tuple[int, int]:
    return (int(guild_id), int(channel_id))


def _is_publish_in_progress(guild_id: int, channel_id: int, window: float = 30.0) -> bool:
    key = _get_publish_state_key(guild_id, channel_id)
    now = time.time()
    with _PUBLISH_LOCK:
        st = _PUBLISH_STATE.get(key)
        if not st:
            return False
        if st.get("status") == "in_progress" and (now - st.get("ts", 0)) <= window:
            return True
    return False


def _mark_publish_state(guild_id: int, channel_id: int, status: str, payload: dict | None = None):
    key = _get_publish_state_key(guild_id, channel_id)
    with _PUBLISH_LOCK:
        _PUBLISH_STATE[key] = {"status": status, "ts": time.time(), "data": payload or {}}


async def _bot_channel_belongs_to_guild(bot, guild_id: int, channel_id: int) -> bool:
    """Harter Live‑Check über den Bot: Existiert der Channel in genau dieser Guild?"""
    if not bot:
        return False
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return False
    try:
        ch = guild.get_channel(int(channel_id))
        if ch is not None:
            return True
        # Fallback: API‑Fetch innerhalb der Guild
        _ = await guild.fetch_channel(int(channel_id))
        return True
    except Exception:
        return False


def _validate_guild_payload(guild: dict) -> bool:
    if not isinstance(guild, dict):
        return False

    guild_id = validate_user_id(guild.get("id"))
    owner_id = validate_user_id(guild.get("owner_id"))
    if guild_id is None or owner_id is None:
        return False

    if not isinstance(guild.get("name", ""), str):
        return False

    members = guild.get("members")
    roles = guild.get("roles")
    channels = guild.get("channels")

    if not isinstance(members, list) or not all(_validate_member_payload(m) for m in members):
        return False
    if not isinstance(roles, list) or not all(_validate_role_payload(r) for r in roles):
        return False
    if channels is not None and (
            not isinstance(channels, list) or not all(_validate_channel_payload(c) for c in channels)):
        return False

    member_count = guild.get("member_count")
    if member_count is not None and not isinstance(member_count, int):
        return False

    icon = guild.get("icon")
    if icon is not None and not isinstance(icon, str):
        return False

    return True


def _validate_stats_payload(stats: dict) -> bool:
    if not isinstance(stats, dict):
        return False
    for key in ("users", "guilds", "commands"):
        value = stats.get(key)
        if not isinstance(value, int) or value < 0:
            return False
    return True


def _validate_last_updated(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


@api_bp.route("/status", methods=["GET"])
def status():
    """Liefert den zuletzt bekannten Bot-Status auf Basis eingehender Heartbeats."""
    stale_after = float(current_app.config.get("HEARTBEAT_STALE_AFTER_SECONDS", 90))
    payload, received_ts = heartbeat_state.snapshot()
    status_data = derive_bot_status(payload, received_ts, stale_after)
    return jsonify(status_data), 200


@api_bp.route("/health", methods=["GET"])
def health():
    """Öffentlicher API-Healthcheck (nur Prozess-Erreichbarkeit)."""
    return jsonify(success=True, api="online"), 200


@api_bp.route("/health/live", methods=["GET"])
def health_live():
    """Liveness-Check: Prozess läuft und kann Anfragen beantworten."""
    return jsonify(success=True, status="live"), 200


@api_bp.route("/health/ready", methods=["GET"])
def health_ready():
    """Readiness-Check: API ist bereit, Anfragen entgegenzunehmen.

    Keine Datenbankprüfung – es wird lediglich geprüft, ob die
    notwendige Konfiguration (interner Service-Token) vorhanden ist,
    sodass geschützte Endpunkte benutzt werden können.
    """
    key_present = bool(get_expected_api_key())
    # Minimaler, unkritischer Output ohne Geheimnisse
    return jsonify(success=True, ready=key_present), 200


@api_bp.route("/diagnostics/guild-state", methods=["GET"])
@require_service_auth
def diagnostics_guild_state():
    """Temporäre Diagnose des Guild-State im laufenden API-Prozess."""
    import os
    import time

    status = guild_state_store.get_sync_status()
    guilds = guild_state_store.get_guilds_ref()

    full_sync_ts = status.get("last_full_sync_ts")
    snapshot_age = (
        round(time.time() - full_sync_ts, 2)
        if full_sync_ts is not None
        else None
    )

    max_age = float(
        current_app.config.get("GUILD_SNAPSHOT_STALE_AFTER_SECONDS", 120)
    )

    return jsonify({
        "success": True,
        "process_id": os.getpid(),
        "store_id": id(guild_state_store),
        "guild_count": len(guilds),
        "target_guild_present": 1141116981697859736 in guilds,
        "last_full_sync_ts": full_sync_ts,
        "last_stats_update_ts": status.get("last_stats_update_ts"),
        "last_update_ts": status.get("last_update_ts"),
        "last_successful_sync_at": status.get("last_successful_sync_at"),
        "snapshot_age_seconds": snapshot_age,
        "max_snapshot_age_seconds": max_age,
        "ready": (
                full_sync_ts is not None
                and (time.time() - full_sync_ts) <= max_age
        ),
    }), 200


@api_bp.route("/internal/guild-membership", methods=["GET"])
@require_service_auth
def get_guild_membership():
    """
    Liefert den aktuellen Astra‑Mitgliedschaftsstatus.

    Zwei Modi:
    - Ohne Parameter: komplette Liste der Guild‑IDs, auf denen Astra installiert ist.
    - Mit Parametern guild_id=... (mehrfach möglich) oder ids=1,2,3:
      liefert pro Guild eine der Antworten: installed | not_installed | unknown.

    Regeln:
    - unknown, wenn kein vollständiger Snapshot vorliegt oder dieser veraltet ist.
    - not_installed nur, wenn ein frischer vollständiger Snapshot vorliegt UND die Guild nicht im Cache ist.
    - installed, wenn ein frischer vollständiger Snapshot vorliegt UND die Guild im Cache ist.
    """
    available, reason, meta = _membership_data_state()

    # IDs aus Query parsen (guild_id mehrfach oder ids kommasepariert)
    raw_ids = request.args.getlist("guild_id")
    ids_param = request.args.get("ids")
    if ids_param:
        raw_ids.extend([p for p in ids_param.split(",") if p.strip()])

    # Wenn keine IDs angefragt wurden → komplette Liste zurückgeben
    cache = get_guild_cache()
    status = guild_state_store.get_sync_status()

    if not raw_ids:
        guild_ids = list(cache.keys()) if available else []
        # Konsistenter Output mit Metadaten
        return jsonify(
            success=True,
            status=("available" if available else "unknown"),
            count=len(guild_ids),
            guild_ids=guild_ids,
            last_full_sync_ts=meta.get("last_full_sync_ts"),
            last_successful_sync_at=status.get("last_successful_sync_at"),
            age_seconds=meta.get("age"),
            max_age_seconds=meta.get("max_age"),
        ), 200

    # Validierung eingehender IDs
    ids: list[int] = []
    for rid in raw_ids:
        parsed = validate_user_id(rid)
        if parsed is None:
            return _api_error(400, "invalid_guild_id", f"Invalid guild_id: {rid}")
        ids.append(parsed)

    memberships: dict[str, str] = {}
    if not available:
        for gid in ids:
            memberships[str(gid)] = "unknown"
    else:
        for gid in ids:
            memberships[str(gid)] = "installed" if gid in cache else "not_installed"

    return jsonify(
        success=True,
        status=("available" if available else "unknown"),
        memberships=memberships,
        last_full_sync_ts=meta.get("last_full_sync_ts"),
        last_successful_sync_at=status.get("last_successful_sync_at"),
        age_seconds=meta.get("age"),
        max_age_seconds=meta.get("max_age"),
    ), 200


@api_bp.route("/heartbeat", methods=["POST"])
@require_service_auth
def heartbeat():
    """Nimmt einen authentifizierten Bot-Heartbeat entgegen."""
    logging.getLogger("astra.api").debug("[Heartbeat] Request eingegangen (auth ok)")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400

    required_fields = ("gateway_connected", "is_ready", "is_connecting", "last_heartbeat")
    if any(field not in payload for field in required_fields):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400

    if not isinstance(payload.get("gateway_connected"), bool):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400
    if not isinstance(payload.get("is_ready"), bool):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400
    if not isinstance(payload.get("is_connecting"), bool):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400
    if not isinstance(payload.get("last_heartbeat"), str) or not payload.get("last_heartbeat").strip():
        return jsonify(success=False, error="Invalid heartbeat payload"), 400

    shards = payload.get("shards")
    if shards is not None and not isinstance(shards, list):
        return jsonify(success=False, error="Invalid heartbeat payload"), 400

    ts = heartbeat_state.update(payload)
    ready, reason, meta = _is_bot_ready_detailed()

    # Bedingtes INFO-Logging bei Zustandswechsel oder wenn Sync benötigt wird
    global _last_ready_state, _last_ready_reason, _last_heartbeat_log_ts
    now = time.time()
    should_log = (ready != _last_ready_state) or (reason != _last_ready_reason) or (not ready)
    if should_log and (now - _last_heartbeat_log_ts >= _HEARTBEAT_LOG_MIN_INTERVAL):
        _last_ready_state = ready
        _last_ready_reason = reason
        _last_heartbeat_log_ts = now
        try:
            import os as _os
            _store_id = id(guild_state_store)
            logger.debug(
                "[Heartbeat] Readiness geändert/erforderlich | pid=%s store_id=%s ready=%s reason=%s last_full_sync_ts=%s age=%.3f max_age=%.3f",
                _os.getpid(),
                _store_id,
                ready,
                reason,
                meta.get("last_full_sync_ts"),
                -1.0 if meta.get("age") is None else float(meta.get("age")),
                float(meta.get("max_age", 0.0)),
            )
        except Exception:
            logger.debug("[Heartbeat] Readiness-Log fehlgeschlagen", exc_info=True)

    return jsonify(success=True, sync_required=not ready), 200


@api_bp.route("/guild-sync", methods=["POST"])
@require_service_auth
def guild_sync():
    _pid = os.getpid()
    _req_start = time.perf_counter()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, error="Invalid sync payload"), 400

    mode = payload.get("mode")
    stats = payload.get("stats")
    last_updated = payload.get("last_updated")

    if mode == "full_snapshot":
        guilds = payload.get("guilds")
        if not isinstance(guilds, list) or not all(_validate_guild_payload(g) for g in guilds):
            return jsonify(success=False, error="Invalid sync payload"), 400
        if not _validate_stats_payload(stats):
            return jsonify(success=False, error="Invalid sync payload"), 400
        if not _validate_last_updated(last_updated):
            return jsonify(success=False, error="Invalid sync payload"), 400

        # Verarbeitung und Diagnose-Logging
        _mode = "full_snapshot"
        _in_count = len(guilds)
        try:
            result = guild_state_store.replace_all(guilds, stats, last_updated)
            _cache = guild_state_store.get_guilds_ref()
            _out_count = len(_cache)
            _target_gid = 1141116981697859736
            _present = _target_gid in _cache
            _status_meta = guild_state_store.get_sync_status()
            _last_full_sync_ts = _status_meta.get("last_full_sync_ts")
            _dur = time.perf_counter() - _req_start
            logger.debug(
                "[GuildSync] pid=%s mode=%s in_guilds=%s out_guilds=%s contains(1141116981697859736)=%s store_id=%s last_full_sync_ts=%s duration=%.4fs result=success",
                _pid,
                _mode,
                _in_count,
                _out_count,
                _present,
                id(guild_state_store),
                _last_full_sync_ts,
                _dur,
            )
            return jsonify(success=True, mode="full_snapshot", guilds=result["guilds"]), 200
        except Exception:
            _dur = time.perf_counter() - _req_start
            logger.exception(
                "[GuildSync] pid=%s mode=%s in_guilds=%s store_id=%s duration=%.4fs result=exception",
                _pid,
                _mode,
                _in_count,
                id(guild_state_store),
                _dur,
            )
            # Trotzdem eine generische Fehlerrückgabe senden
            return jsonify(success=False, error="Sync failed"), 500

    if mode == "stats_only":
        if not _validate_stats_payload(stats):
            return jsonify(success=False, error="Invalid sync payload"), 400
        guild_state_store.update_stats(stats)
        return jsonify(success=True, mode="stats_only"), 200

    return jsonify(success=False, error="Invalid sync mode"), 400


def _get_server_data_state() -> tuple[bool, str | None]:
    status = guild_state_store.get_sync_status()
    full_sync_ts = status.get("last_full_sync_ts")
    if full_sync_ts is None:
        return False, "Guild data not synchronized"
    max_age = float(current_app.config.get("GUILD_SNAPSHOT_STALE_AFTER_SECONDS", 120))
    if (time.time() - full_sync_ts) > max_age:
        return False, "Guild data is stale"
    return True, None


@api_bp.route("/dashboard/stats", methods=["GET"])
@require_service_auth
def get_dashboard_stats():
    stats, last_successful_sync, full_sync_ts, stats_update_ts = guild_state_store.stats_snapshot()
    stale_after = float(current_app.config.get("GUILD_SNAPSHOT_STALE_AFTER_SECONDS", 120))

    # Statistiken sind stale, wenn weder ein Full-Snapshot noch ein Stats-Update innerhalb des Zeitfensters erfolgte
    last_any_update = max(filter(None, [full_sync_ts, stats_update_ts]), default=0)
    is_stale = last_any_update == 0 or (time.time() - last_any_update) > stale_after

    return jsonify(
        success=True,
        stats=stats,
        last_successful_sync=last_successful_sync,
        stale=is_stale,
    ), 200


@api_bp.route("/servers", methods=["GET"])
@require_service_auth
def get_user_servers():
    """Gibt alle Discord-Server zurück, auf denen der Bot ist und der Benutzer Verwaltungsrechte hat."""
    started = time.perf_counter()
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guilds_list = list(cache.values())

    user_servers = []
    total_guilds = len(guilds_list)
    permission_matches = 0
    errors = 0

    for guild in guilds_list:
        try:
            perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
            if perm_info is not None:
                permission_matches += 1
                user_servers.append(serialize_guild_summary(guild, perm_info))
        except Exception as e:
            errors += 1
            logger.error(f"Fehler bei Berechtigungsprüfung in einer Guild: {e}")
            continue

    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    logger.info(
        "/servers Anfrage verarbeitet: guilds=%s authorized=%s errors=%s duration_ms=%s",
        total_guilds,
        permission_matches,
        errors,
        duration_ms,
    )

    return jsonify(success=True, count=len(user_servers), servers=user_servers), 200


@api_bp.route("/servers/public", methods=["GET"])
@require_service_auth
def get_public_servers():
    """Gibt eine öffentliche Liste aller Discord-Server zurück, auf denen der Bot aktiv ist.

    Authentifizierung erfolgt ausschließlich über den internen API‑Key (Bearer Token).
    Es ist kein user_id Parameter erforderlich.

    Antwortformat:
    {
      "servers": [
        { "id": "...", "name": "...", "icon": "a_..."|null, "member_count": 123 }
      ]
    }
    """
    # Prüfe, ob die Guild-Daten bereit und frisch sind
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    # Optionales Limit aus Konfiguration, Default im empfohlenen Bereich 20–30
    try:
        limit = int(current_app.config.get("PUBLIC_SERVERS_LIMIT", 24))
        if limit <= 0:
            limit = 24
    except Exception:
        limit = 24

    cache = get_guild_cache()
    guilds_list = list(cache.values())

    # Minimale Projektion der benötigten Felder je Guild
    servers = []
    for g in guilds_list:
        try:
            if isinstance(g, dict):
                gid = str(g.get("id", "")).strip()
                name = g.get("name", "")
                icon = g.get("icon")
                member_count = g.get("member_count")
            else:
                gid = str(getattr(g, "id", "")).strip()
                name = getattr(g, "name", "")
                icon_obj = getattr(g, "icon", None)
                icon = icon_obj.key if icon_obj else None
                member_count = getattr(g, "member_count", None)

            # Nur Guilds mit valider ID und Name berücksichtigen
            if not gid or not isinstance(name, str) or name == "":
                continue

            # member_count als Zahl behandeln; fehlend -> 0
            try:
                mc = int(member_count) if member_count is not None else 0
            except Exception:
                mc = 0

            servers.append({
                "id": gid,
                "name": name,
                "icon": icon if (isinstance(icon, str) and icon.strip()) else None,
                "member_count": mc,
            })
        except Exception as e:
            logger.error(f"Fehler beim Serialisieren einer Guild für /servers/public: {e}")
            continue

    # Nach member_count absteigend sortieren und begrenzen
    servers.sort(key=lambda s: s.get("member_count", 0), reverse=True)
    if limit is not None:
        servers = servers[:limit]

    # Gemäß Vorgabe KEIN success/count Wrapper – nur { "servers": [...] }
    return jsonify(servers=servers), 200


@api_bp.route("/servers/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_server_detail(guild_id: int):
    """Gibt Detailinformationen zu einem Discord-Server zurück, falls der Benutzer berechtigt ist."""
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)

    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    return jsonify(
        success=True,
        server=serialize_guild_detail(guild, perm_info),
    ), 200


async def _fetch_guild_stats_30d_async(pool, guild_id: int) -> dict:
    """
    Liefert Summen und Tageswerte (letzte 30 Tage) aus analytics_daily_guild
    für die Keys 'messages' und 'voice_minutes'.
    """
    # Wir holen rohe Tageswerte und summieren in Python, um flexibel zu bleiben
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT date, messages, voice_minutes
                FROM analytics_daily_guild
                WHERE guild_id = %s
                  AND date >= CURDATE() - INTERVAL 30 DAY
                ORDER BY date ASC
                """,
                (guild_id,),
            )
            rows = await cur.fetchall() or []

    # rows: list of tuples (date, messages, voice_minutes)
    daily = []
    total_messages = 0
    total_voice = 0
    for r in rows:
        d, m, v = r[0], int(r[1] or 0), int(r[2] or 0)
        total_messages += m
        total_voice += v
        # ISO-Date ohne Zeit
        daily.append({
            "date": getattr(d, 'isoformat', lambda: str(d))(),
            "messages": m,
            "voice_minutes": v,
        })

    return {
        "messages_30d": int(total_messages),
        "voice_minutes_30d": int(total_voice),
        "daily": daily,
    }


@api_bp.route("/servers/<int:guild_id>/stats30d", methods=["GET"])
@require_service_auth
def get_server_stats_30d(guild_id: int):
    """Gibt Mitgliederzahl (aktuell) sowie Nachrichten- und Voice-Minuten der letzten 30 Tage zurück."""
    # Daten-Snapshot-Status prüfen (analog zu anderen /servers-Endpoints)
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    # user_id aus Query oder Header
    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    # Guild und Berechtigungen prüfen
    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Mitgliederzahl aus Guild-Objekt (member_count ist robust verfügbar)
    members = None
    try:
        members = int(getattr(guild, "member_count", None) or 0)
    except Exception:
        members = 0

    # DB-Pool und Abfrage der letzten 30 Tage
    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        stats = api_db.run_coro(_fetch_guild_stats_30d_async(pool, guild_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to fetch 30d stats for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load stats"), 500

    return jsonify(
        success=True,
        guild_id=str(guild_id),
        members=members,
        messages_30d=stats.get("messages_30d", 0),
        voice_minutes_30d=stats.get("voice_minutes_30d", 0),
        daily=stats.get("daily", []),
    ), 200


@api_bp.route("/servers/<int:guild_id>/roles", methods=["GET"])
@require_service_auth
def get_server_roles(guild_id: int):
    """Gibt die Rollen eines Servers anhand echter Discord-Daten zurück (keine Cache-Simulation)."""
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Über IPC beim Bot abfragen
    status_code, data = _ipc_request(
        "/ipc/resources/roles",
        {"guild_id": str(guild_id)},
        timeout=6.0,
    )
    if status_code == 200 and data.get("success"):
        return jsonify(success=True, roles=data.get("roles", [])), 200
    if status_code == 404:
        return jsonify(success=False, error="Server not found"), 404
    if status_code in (401, 502):
        return jsonify(success=False, error="Service not ready"), 503
    if status_code in (503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error="Failed to fetch roles"), 500


@api_bp.route("/servers/<int:guild_id>/channels", methods=["GET"])
@require_service_auth
def get_server_channels(guild_id: int):
    """Gibt alle sichtbaren Text/Voice/Thread/Stage Kanäle inkl. Typ und parent_id zurück."""
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Über IPC beim Bot abfragen
    status_code, data = _ipc_request(
        "/ipc/resources/channels",
        {"guild_id": str(guild_id)},
        timeout=6.0,
    )
    if status_code == 200 and data.get("success"):
        return jsonify(success=True, channels=data.get("channels", [])), 200
    if status_code == 404:
        return jsonify(success=False, error="Server not found"), 404
    if status_code in (401, 502):
        return jsonify(success=False, error="Service not ready"), 503
    if status_code in (503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error="Failed to fetch channels"), 500


@api_bp.route("/servers/<int:guild_id>/categories", methods=["GET"])
@require_service_auth
def get_server_categories(guild_id: int):
    """Gibt alle echten Discord-Kategorien zurück (id, name)."""
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Über IPC beim Bot abfragen
    status_code, data = _ipc_request(
        "/ipc/resources/categories",
        {"guild_id": str(guild_id)},
        timeout=6.0,
    )
    if status_code == 200 and data.get("success"):
        return jsonify(success=True, categories=data.get("categories", [])), 200
    if status_code == 404:
        return jsonify(success=False, error="Server not found"), 404
    if status_code in (401, 502):
        return jsonify(success=False, error="Service not ready"), 503
    if status_code in (503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error="Failed to fetch categories"), 500


# Neue: Server-Mitglieder (ressourcenorientiert für Dashboard)
@api_bp.route("/servers/<int:guild_id>/members", methods=["GET"])
@require_service_auth
@rate_limit(scope="server_members", limit=10, per_seconds=60)
def get_server_members(guild_id: int):
    """
    Gibt Servermitglieder für Dropdowns/Zuordnungen im Dashboard zurück.

    - Authentifiziert via Service‑Token und autorisiert gegen Guild‑Rechte des Benutzers (user_id).
    - Unterstützt Pagination über `limit` (max 200) und `after` (Snowflake; exklusive Cursor‑Pagination).
    - Liefert: id, username, display_name, avatar.
    - Wenn die Members‑Intent nicht aktiv ist oder Discord den Abruf verbietet, verständlichen Fehler zurückgeben.
    """
    server_data_ready, error = _get_server_data_state()
    if not server_data_ready:
        return jsonify(success=False, error=error), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    # Pagination-Parameter
    raw_limit = request.args.get("limit", "50")
    raw_after = request.args.get("after")  # Cursor (Snowflake) – exklusiv
    try:
        limit = int(raw_limit)
        if limit <= 0:
            limit = 50
        if limit > 200:
            limit = 200
    except Exception:
        return jsonify(success=False, error="Invalid limit"), 400

    after_obj = None
    if raw_after:
        try:
            after_obj = discord.Object(id=int(raw_after))  # type: ignore
        except Exception:
            return jsonify(success=False, error="Invalid after"), 400

    cache = get_guild_cache()
    guild_snapshot = cache.get(guild_id)
    if not guild_snapshot:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild_snapshot, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    bot = get_bot_instance()
    if bot is None:
        return jsonify(success=False, error="Service not ready"), 503

    # Prüfe Members‑Intent – ohne diese können wir regulär nicht listen.
    intents = getattr(bot, "intents", None)
    if not intents or not getattr(intents, "members", False):
        return jsonify(success=False, error="Members intent unavailable"), 503

    async def _bot_fetch_members(_bot, _guild_id: int, _limit: int, _after: discord.Object | None):
        g = _bot.get_guild(int(_guild_id))
        if g is None:
            raise RuntimeError("Guild not found")
        # REST‑Pfad: fetch_members nutzt Discord HTTP und erfordert Intents.members
        # Achtung: fetch_members liefert einen AsyncIterator
        members = []
        async for m in g.fetch_members(limit=_limit, after=_after):  # type: ignore
            members.append({
                "id": str(m.id),
                "username": m.name,
                "display_name": getattr(m, "display_name", m.name),
                "avatar": str(getattr(getattr(m, "display_avatar", None), "url", None) or ""),
            })
        # Cursor für Weiterblättern bestimmen: letzter Member als neuer after‑Wert
        next_after = members[-1]["id"] if members else None
        return {"members": members, "next_after": next_after}

    try:
        result = submit_bot_task(_bot_fetch_members(bot, guild_id, limit, after_obj), timeout=10.0)
    except discord.Forbidden:  # type: ignore
        return jsonify(success=False, error="Forbidden by Discord"), 403
    except asyncio.TimeoutError:
        return jsonify(success=False, error="Timeout"), 504
    except Exception:
        logger.exception("Failed to fetch members via bot for guild %s", guild_id)
        return jsonify(success=False, error="Failed to fetch members"), 500

    return jsonify(success=True, **result), 200


# ---------------------------------------------
# Command-Nutzungsstatistik (letzte 7 Tage)
# ---------------------------------------------

def _weekday_label_de(dt: datetime) -> str:
    # Montag=0 ... Sonntag=6 – volle deutsche Namen
    labels = [
        "Montag",
        "Dienstag",
        "Mittwoch",
        "Donnerstag",
        "Freitag",
        "Samstag",
        "Sonntag",
    ]
    return labels[dt.weekday()]


async def _fetch_command_usage_7d_global_async(pool, start_utc: datetime, end_utc: datetime):
    # Globale Aggregation nach UTC-Kalendertag (DATE(used_at)) im Intervall [start_utc, end_utc)
    # WICHTIG: kein guild_id-Filter
    sql = (
        """
        SELECT DATE(used_at) AS d, COUNT(*) AS c
        FROM command_usage
        WHERE used_at >= %s
          AND used_at < %s
        GROUP BY d
        ORDER BY d ASC
        """
    )
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                sql,
                (
                    start_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    end_utc.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            rows = await cur.fetchall()
            return {str(r[0]): str(r[1]) for r in rows}


@api_bp.route("/statistics/commands", methods=["GET"])
@require_service_auth
def get_global_command_stats():
    """Liefert die tägliche Anzahl ausgeführter Commands (letzte 7 UTC-Tage) global über alle Guilds.

    Sicherheitsanforderungen:
    - Service-Auth via Bearer Token
    - Keine guild- oder user-spezifische Berechtigungsprüfung (globale Aggregation)
    - Parametrisierte SQL-Abfrage (über aiomysql) ohne guild_id-Filter
    """
    # Eigenen API‑DB‑Pool abrufen
    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    # Zeitfenster bestimmen: letzte 7 vollen Kalendertage in UTC inkl. heute
    now_utc = datetime.now(timezone.utc)
    today_utc = datetime(year=now_utc.year, month=now_utc.month, day=now_utc.day, tzinfo=timezone.utc)
    start_utc = today_utc - timedelta(days=6)
    end_utc = today_utc + timedelta(days=1)  # exklusive Obergrenze, verhindert Zukunftsdaten

    # Asynchrone DB-Abfrage im eigenen API‑Event‑Loop ausführen
    try:
        result_map = api_db.run_coro(
            _fetch_command_usage_7d_global_async(pool, start_utc, end_utc),
            timeout=float(current_app.config.get("DB_QUERY_TIMEOUT_SECONDS", 5.0)),
        )
    except FuturesTimeoutError:
        return jsonify(success=False, error="Upstream timeout while fetching statistics"), 504
    except Exception:
        # Keine DB-Fehlerdetails nach außen geben
        return jsonify(success=False, error="Failed to fetch statistics"), 500

    # Sieben Datenpunkte generieren, fehlende Tage mit 0 auffüllen
    data_points = []
    total = 0
    for i in range(7):
        day = start_utc + timedelta(days=i)
        date_str = day.strftime("%Y-%m-%d")
        count = int(result_map.get(date_str, 0))
        total += count
        data_points.append({
            "date": date_str,
            "weekday": _weekday_label_de(day),
            "count": count,
        })

    return jsonify(
        period="7d",
        total=total,
        data=data_points,
    ), 200


# ---------------------------------------------
# Moderation: Warnungen
# ---------------------------------------------


@api_bp.route("/moderation/warns/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_guild_warns(guild_id: int):
    """Gibt alle Verwarnungen einer Guild zurück (flache Liste)."""
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        warns = api_db.run_coro(svc_fetch_all_warns(pool, guild_id), timeout=7.0)
    except Exception:
        logger.exception("Failed to fetch guild warns for guild %s", guild_id)
        return jsonify(success=False, error="Failed to fetch warns"), 500

    return jsonify(success=True, count=len(warns), warns=warns), 200


@api_bp.route("/moderation/warns/<int:guild_id>/<int:member_id>", methods=["GET"])
@require_service_auth
def get_member_warns(guild_id: int, member_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")  # aufrufender Benutzer
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        warns = api_db.run_coro(svc_fetch_warns(pool, guild_id, member_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to fetch member warns for guild %s user %s", guild_id, member_id)
        return jsonify(success=False, error="Failed to fetch warns"), 500

    return jsonify(success=True, count=len(warns), warns=warns), 200


@api_bp.route("/moderation/warns/<int:guild_id>/<int:member_id>", methods=["DELETE"])
@require_service_auth
@rate_limit(scope="warns_delete_member", limit=20, per_seconds=60)
def delete_member_warns(guild_id: int, member_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Entweder einzelner warn_id oder alle
    warn_id_param = request.args.get("warn_id")
    all_flag = request.args.get("all")
    warn_id_val = None
    if warn_id_param is not None:
        try:
            warn_id_val = int(str(warn_id_param).strip())
            if warn_id_val < 0:
                raise ValueError()
        except Exception:
            return jsonify(success=False, error="Invalid warn_id"), 400

    if warn_id_val is None and not (isinstance(all_flag, str) and all_flag.lower() in ("1", "true", "yes")):
        return jsonify(success=False, error="Missing warn_id or all=true"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        deleted = api_db.run_coro(svc_delete_warns(pool, guild_id, member_id, warn_id_val), timeout=5.0)
    except Exception:
        logger.exception("Failed to delete warns for guild %s user %s", guild_id, member_id)
        return jsonify(success=False, error="Failed to delete warns"), 500

    return jsonify(success=True, deleted=int(deleted)), 200


@api_bp.route("/moderation/members/lookup/<int:guild_id>", methods=["GET"])
@require_service_auth
@rate_limit(scope="member_lookup", limit=30, per_seconds=60)
def lookup_members(guild_id: int):
    """
    Löst eine Liste von User-IDs in Benutzerprofile (Name, Avatar) auf.
    Eingabe: Query-Parameter 'user_ids' (kommagetrennt).
    """
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_ids = request.args.get("user_ids", "")
    if not raw_user_ids:
        return jsonify(success=True, members={}), 200

    target_ids = []
    for rid in raw_user_ids.split(","):
        uid = validate_user_id(rid.strip())
        if uid:
            target_ids.append(uid)

    if not target_ids:
        return jsonify(success=True, members={}), 200

    # Nur die ersten 50 IDs pro Request erlauben
    target_ids = target_ids[:50]

    # Berechtigung des Aufrufers prüfen (wie bei anderen Moderations-Endpunkten)
    caller_id_raw = request.args.get("user_id") or request.headers.get("X-User-ID")
    caller_id = validate_user_id(caller_id_raw)
    if caller_id is None:
        return jsonify(success=False, error="Missing or invalid user_id"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, caller_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Abfrage über IPC, da Bot in eigenem Prozess läuft
    try:
        payload = {
            "guild_id": guild_id,
            "user_ids": target_ids
        }
        # _ipc_request ist in api/routes.py definiert und nutzt aiohttp-POST
        status, resp = _ipc_request("/ipc/resources/members/lookup", payload)

        if status == 200 and resp.get("success"):
            return jsonify(success=True, members=resp.get("members", {})), 200
        elif status == 404:
            return jsonify(success=False, error="Server not found in bot cache"), 404
        elif status == 503:
            return jsonify(success=False, error="Bot service currently unavailable"), 503
        else:
            return jsonify(success=False, error=resp.get("code") or "IPC request failed"), status or 500

    except Exception:
        logger.exception("Failed to lookup members via IPC for guild %s", guild_id)
        return jsonify(success=False, error="Failed to lookup members"), 500


@api_bp.route("/discord/users/<int:user_id>/profile", methods=["GET"])
@require_service_auth
def get_discord_user_profile(user_id: int):
    """Gibt Basis-Profilinformationen zu einer Discord-User-ID zurück.
    Verwendet die bestehende interne IPC-Verbindung zum Bot.
    """
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    # user_id validieren (Format + >0)
    uid = validate_user_id(str(user_id))
    if uid is None:
        return jsonify(success=False, error="Invalid user_id"), 400

    try:
        status, resp = _ipc_request("/ipc/discord/user_profile", {"user_id": uid})
    except Exception:
        logger.exception("IPC user_profile request failed for user %s", uid)
        return jsonify(success=False, error="IPC unavailable"), 503

    # Status-Abbildung
    if status == 200 and isinstance(resp, dict) and resp.get("success"):
        p = resp.get("profile") or {}
        profile = {
            "user_id": p.get("user_id") or str(uid),
            "username": p.get("username") or "",
            "global_name": p.get("global_name"),
            "display_name": p.get("display_name") or p.get("global_name") or p.get("username") or "",
            "avatar_url": p.get("avatar_url") or "",
        }
        return jsonify(success=True, profile=profile), 200

    if status == 404 or (isinstance(resp, dict) and resp.get("code") in {"user_not_found"}):
        return jsonify(success=False, error="User not found"), 404

    if status in (401, 403):
        # interne Autorisierung oder Bot verweigert – als Service-Problem weitergeben
        return jsonify(success=False, error="Forbidden"), 403

    if status in (502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503

    # Unbekannter Fehler
    err_code = resp.get("code") if isinstance(resp, dict) else "profile_failed"
    return jsonify(success=False, error=err_code), status or 500


# Serverweite Löschung aller Warns einer Guild
@api_bp.route("/moderation/warns/<int:guild_id>", methods=["DELETE"])
@require_service_auth
@rate_limit(scope="warns_delete_guild", limit=10, per_seconds=60)
def delete_guild_warns(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400

    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        deleted = api_db.run_coro(svc_delete_guild_warns(pool, guild_id), timeout=10.0)
    except Exception:
        logger.exception("Failed to delete all guild warns for guild %s", guild_id)
        return jsonify(success=False, error="Failed to delete warns"), 500

    return jsonify(success=True, deleted=int(deleted)), 200


# ---------------------------------------------
# Moderation: AutoMod
# ---------------------------------------------


@api_bp.route("/moderation/automod/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_automod_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        config = api_db.run_coro(svc_load_automod(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("AutoMod config loading failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load automod config"), 500

    return jsonify(success=True, config=config), 200


@api_bp.route("/moderation/automod/<int:guild_id>", methods=["PUT"])
@require_service_auth
@rate_limit(scope="automod_put", limit=20, per_seconds=60)
def put_automod_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}

    # Validierung
    rules = payload.get("rules")
    if rules is not None:
        if not isinstance(rules, list):
            return jsonify(success=False, error="Invalid rules format"), 400
        for r in rules:
            if not isinstance(r, dict):
                return jsonify(success=False, error="Invalid rule item"), 400
            try:
                _ = int(r.get("warns"))
                _a = str(r.get("action"))
                t = r.get("timeout_seconds")
                if t is not None:
                    _ = int(t)
            except Exception:
                return jsonify(success=False, error="Invalid rule values"), 400

    capslock = payload.get("capslock")
    if capslock is not None:
        if not isinstance(capslock, dict):
            return jsonify(success=False, error="Invalid capslock format"), 400
        try:
            if capslock.get("percent") is not None:
                _ = int(capslock.get("percent"))
            if capslock.get("enabled") is not None:
                _ = bool(capslock.get("enabled"))
        except Exception:
            return jsonify(success=False, error="Invalid capslock values"), 400

    blacklist = payload.get("blacklist")
    if blacklist is not None:
        if not isinstance(blacklist, dict):
            return jsonify(success=False, error="Invalid blacklist format"), 400
        if blacklist.get("words") is not None and not isinstance(blacklist.get("words"), list):
            return jsonify(success=False, error="Invalid blacklist words"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        api_db.run_coro(
            svc_save_automod(pool, guild_id, rules=rules, capslock=capslock, blacklist=blacklist),
            timeout=10.0,
        )
    except Exception:
        logger.exception("AutoMod config save failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save automod config"), 500

    # Nach Speicherung aktuelle Konfig zurückgeben
    try:
        config = api_db.run_coro(svc_load_automod(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("AutoMod config reload after save failed for guild %s", guild_id)
        config = None

    return jsonify(success=True, config=config), 200


# ---------------------------------------------
# Moderation: Modlog
# ---------------------------------------------


@api_bp.route("/moderation/modlog/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_modlog(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        cfg = api_db.run_coro(svc_get_modlog_cfg(pool, guild_id), timeout=5.0)
    except Exception:
        return jsonify(success=False, error="Failed to load modlog config"), 500

    return jsonify(success=True, channelId=(str(cfg.get("channel_id")) if cfg.get("channel_id") else None),
                   status=int(cfg.get("status", 1))), 200


@api_bp.route("/moderation/modlog/<int:guild_id>", methods=["PUT"])
@require_service_auth
@rate_limit(scope="modlog_put", limit=30, per_seconds=60)
def put_modlog(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}
    raw_channel_id = payload.get("channel_id")
    try:
        channel_id = int(str(raw_channel_id).strip()) if raw_channel_id is not None else None
        if channel_id is not None and channel_id <= 0:
            raise ValueError()
    except Exception:
        return jsonify(success=False, error="Invalid channel_id"), 400

    # Optional: status-Flag (0/1)
    raw_status = payload.get("status")
    status_flag: int | None = None
    if raw_status is not None:
        try:
            status_flag = 1 if int(raw_status) != 0 else 0
        except Exception:
            return jsonify(success=False, error="Invalid status"), 400

    # Validierung: Falls Kanalliste im Snapshot vorhanden ist, prüfen, ob Kanal zur Guild gehört
    channels = guild.get("channels") if isinstance(guild, dict) else []
    if channel_id is not None and isinstance(channels, list) and channels:
        in_guild = any(validate_user_id(c.get("id")) == channel_id for c in channels)
        if not in_guild:
            return jsonify(success=False, error="Channel does not belong to the guild"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        api_db.run_coro(svc_set_modlog_cfg(pool, guild_id, channel_id, status_flag), timeout=5.0)
    except Exception:
        return jsonify(success=False, error="Failed to save modlog config"), 500

    return jsonify(success=True), 200


# ---------------------------------------------
# Moderation: Blacklist (Status & Wörter)
# ---------------------------------------------


def _require_guild_and_perm_for_blacklist(guild_id: int):
    """Hilfsfunktion für wiederholte Prüfungen (bereit/Server/Berechtigung)."""
    if not is_bot_ready():
        return None, (jsonify(success=False, error="Service not ready"), 503)

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return None, (jsonify(success=False, error="Invalid user_id format"), 400)

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return None, (jsonify(success=False, error="Server not found"), 404)

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return None, (jsonify(success=False, error="Forbidden: Insufficient permissions"), 403)

    return guild, None


@api_bp.route("/moderation/blacklist/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_blacklist(guild_id: int):
    guild, error = _require_guild_and_perm_for_blacklist(guild_id)
    if error:
        return error

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        data = api_db.run_coro(svc_get_blacklist(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Blacklist fetch failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load blacklist"), 500

    return jsonify(success=True, blacklist=data), 200


@api_bp.route("/moderation/blacklist/<int:guild_id>/status", methods=["POST"])
@require_service_auth
def post_blacklist_status(guild_id: int):
    guild, error = _require_guild_and_perm_for_blacklist(guild_id)
    if error:
        return error

    payload = request.get_json(silent=True) or {}
    status = payload.get("status")
    try:
        status_int = 1 if int(status) == 1 else 0
    except Exception:
        return jsonify(success=False, error="Invalid status"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        saved = api_db.run_coro(svc_set_blacklist_status(pool, guild_id, status_int), timeout=5.0)
    except Exception:
        logger.exception("Blacklist status update failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to update status"), 500

    return jsonify(success=True, status=int(saved)), 200


@api_bp.route("/moderation/blacklist/<int:guild_id>/words", methods=["GET"])
@require_service_auth
def get_blacklist_words(guild_id: int):
    guild, error = _require_guild_and_perm_for_blacklist(guild_id)
    if error:
        return error

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        data = api_db.run_coro(svc_get_blacklist(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Blacklist fetch failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load blacklist"), 500

    return jsonify(success=True, words=list(data.get("words") or [])), 200


@api_bp.route("/moderation/blacklist/<int:guild_id>/words", methods=["POST"])
@require_service_auth
def post_blacklist_words(guild_id: int):
    guild, error = _require_guild_and_perm_for_blacklist(guild_id)
    if error:
        return error

    payload = request.get_json(silent=True) or {}
    words = payload.get("words")
    if not isinstance(words, list):
        return jsonify(success=False, error="Invalid words format"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        inserted = api_db.run_coro(svc_add_blacklist_words(pool, guild_id, words), timeout=8.0)
    except Exception:
        logger.exception("Blacklist add words failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to add words"), 500

    return jsonify(success=True, inserted=int(inserted)), 200


@api_bp.route("/moderation/blacklist/<int:guild_id>/words", methods=["DELETE"])
@require_service_auth
def delete_blacklist_words(guild_id: int):
    guild, error = _require_guild_and_perm_for_blacklist(guild_id)
    if error:
        return error

    payload = request.get_json(silent=True) or {}
    words = payload.get("words")
    if not isinstance(words, list):
        return jsonify(success=False, error="Invalid words format"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        deleted = api_db.run_coro(svc_remove_blacklist_words(pool, guild_id, words), timeout=8.0)
    except Exception:
        logger.exception("Blacklist remove words failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to remove words"), 500

    return jsonify(success=True, deleted=int(deleted)), 200


# ---------------------------------------------
# Autorole (Join Roles & Bot Roles)
# ---------------------------------------------


@api_bp.route("/guilds/<int:guild_id>/autorole", methods=["GET"])
@require_service_auth
def get_autorole(guild_id: int):
    # Service-/Daten-Bereitschaft
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        cfg = api_db.run_coro(svc_load_autorole(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load autorole config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load autorole config"), 500

    # Angereichert mit Rollennamen (falls vorhanden)
    def role_name(role_id: int | None) -> str | None:
        if not role_id:
            return None
        try:
            # Bevorzugt Live‑Guild, dann Snapshot‑Cache (Dict)
            bot = get_bot_instance()
            live_g = getattr(bot, "get_guild", lambda _id: None)(guild_id) if bot is not None else None
            if live_g is not None:
                r = getattr(live_g, "get_role", lambda _id: None)(int(role_id))
                if r is not None:
                    return getattr(r, "name", None)
            # Fallback: Snapshot‑Dict
            if isinstance(guild, dict):
                roles = (guild or {}).get("roles") or []
                rid = int(role_id)
                for rd in roles:
                    try:
                        if int(str(rd.get("id"))) == rid:
                            return rd.get("name")
                    except Exception:
                        continue
            else:
                r = getattr(guild, "get_role", lambda _id: None)(int(role_id))
                return getattr(r, "name", None)
        except Exception:
            return None

    return jsonify(
        success=True,
        join_role={
            "enabled": bool(cfg.get("join_enabled")),
            "role_id": str(cfg.get("join_role_id")) if cfg.get("join_role_id") else None,
            "role_name": role_name(cfg.get("join_role_id")),
        },
        bot_role={
            "enabled": bool(cfg.get("bot_enabled")),
            "role_id": str(cfg.get("bot_role_id")) if cfg.get("bot_role_id") else None,
            "role_name": role_name(cfg.get("bot_role_id")),
        },
    ), 200


@api_bp.route("/guilds/<int:guild_id>/autorole", methods=["PUT"])
@require_service_auth
def put_autorole(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    payload = request.get_json(silent=True) or {}

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Eingaben parsen/validieren
    def _as_bool(value):
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, str)):
            s = str(value).strip().lower()
            if s in ("1", "true", "yes", "on"): return True
            if s in ("0", "false", "no", "off"): return False
        return None

    join_enabled = _as_bool(payload.get("join_enabled"))
    bot_enabled = _as_bool(payload.get("bot_enabled"))

    def _as_id(v):
        if v is None:
            return None
        try:
            i = int(str(v).strip())
            return i if i > 0 else None
        except Exception:
            return None

    join_role_id = _as_id(payload.get("join_role_id"))
    bot_role_id = _as_id(payload.get("bot_role_id"))

    # Rollen validieren, falls gesetzt
    def _validate_role(role_id: int) -> tuple[bool, str | None]:
        # Rolle bevorzugt über die Live‑Bot‑Guild auflösen, dann über den Snapshot‑Cache (Dict)
        bot = get_bot_instance()
        live_guild = getattr(bot, "get_guild", lambda _id: None)(guild_id) if bot is not None else None
        role = None
        role_from_live = False
        if live_guild is not None:
            try:
                role = getattr(live_guild, "get_role", lambda _id: None)(role_id)
                if role is not None:
                    role_from_live = True
            except Exception:
                role = None
        if role is None:
            # Snapshot als Dict verwenden
            if isinstance(guild, dict):
                try:
                    roles = (guild or {}).get("roles") or []
                    rid = int(role_id)
                    for rd in roles:
                        try:
                            if int(str(rd.get("id"))) == rid:
                                role = rd  # Dict-Repräsentation
                                break
                        except Exception:
                            continue
                except Exception:
                    role = None
            else:
                role = getattr(guild, "get_role", lambda _id: None)(role_id)
        if role is None:
            return False, "role_not_found"

        # Prüfung auf @everyone
        try:
            if getattr(role, "is_default", lambda: False)():
                return False, "invalid_role"
        except Exception:
            # Fallback: Bei Dict oder generisch über Namen/Flag prüfen
            try:
                if isinstance(role, dict):
                    if role.get("is_default") is True or (str(role.get("name")) == "@everyone"):
                        return False, "invalid_role"
                else:
                    if getattr(role, "name", "@everyone") == "@everyone":
                        return False, "invalid_role"
            except Exception:
                pass

        # Zusätzliche, serverseitige Berechtigungsprüfung:
        # - Benutzer muss Manage Roles (oder Admin/Owner) besitzen
        # - Benutzer darf nur Rollen unterhalb seiner höchsten Rolle wählen
        # - Bot muss die Rolle verwalten können (Position)
        if live_guild is not None and role_from_live:
            # Benutzerberechtigungen prüfen
            try:
                member = live_guild.get_member(int(user_id))
            except Exception:
                member = None
            if member is None:
                return False, "forbidden"
            perms = getattr(member, "guild_permissions", None)
            is_admin = bool(getattr(perms, "administrator", False)) if perms else False
            can_manage_roles = bool(getattr(perms, "manage_roles", False)) if perms else False
            is_owner = (getattr(live_guild, "owner_id", None) == getattr(member, "id", None))
            if not (is_owner or is_admin or can_manage_roles):
                return False, "forbidden"
            # Hierarchie des Benutzers
            try:
                top_user_role = getattr(member, "top_role", None)
                if top_user_role is None or role >= top_user_role:
                    return False, "role_above_user"
            except Exception:
                return False, "forbidden"

        # Hierarchie mit Bot nur prüfen, wenn eine Live‑Guild UND eine Live‑Role vorliegt
        if bot is not None and live_guild is not None and role_from_live:
            g = live_guild
            if g and getattr(g, "me", None) and getattr(g.me, "top_role", None):
                try:
                    if role >= g.me.top_role:
                        return False, "role_not_manageable"
                except Exception:
                    # Vergleich nicht möglich – konservativ fehlschlagen
                    return False, "role_not_manageable"
        # Wenn kein Live‑Objekt verfügbar ist, akzeptieren wir die ID; DB schreibt und tatsächliche Vergabe
        # erfolgt später zur Laufzeit.
        return True, None

    # Rollen NUR validieren, wenn das jeweilige Feature aktiviert werden soll
    # (Deaktivierte Features sollen nicht an veralteten/ungültigen gespeicherten IDs scheitern.)
    if join_enabled is True and join_role_id is not None:
        ok, code = _validate_role(join_role_id)
        if not ok:
            if code == "role_not_found":
                return jsonify(success=False, code="role_not_found",
                               error="Rolle existiert nicht auf diesem Server."), 400
            if code == "role_not_manageable":
                return jsonify(success=False, code="invalid_role",
                               error="Die ausgewählte Rolle kann nicht verwaltet werden."), 400
            if code in {"forbidden", "role_above_user"}:
                return jsonify(success=False, code="forbidden",
                               error="Unzureichende Berechtigungen für diese Rolle."), 403
            return jsonify(success=False, code="invalid_role", error="Ungültige Rolle."), 400

    if bot_enabled is True and bot_role_id is not None:
        ok, code = _validate_role(bot_role_id)
        if not ok:
            if code == "role_not_found":
                return jsonify(success=False, code="role_not_found",
                               error="Rolle existiert nicht auf diesem Server."), 400
            if code == "role_not_manageable":
                return jsonify(success=False, code="invalid_role",
                               error="Die ausgewählte Rolle kann nicht verwaltet werden."), 400
            if code in {"forbidden", "role_above_user"}:
                return jsonify(success=False, code="forbidden",
                               error="Unzureichende Berechtigungen für diese Rolle."), 403
            return jsonify(success=False, code="invalid_role", error="Ungültige Rolle."), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        saved = api_db.run_coro(
            svc_save_autorole(
                pool,
                guild_id,
                join_enabled=join_enabled,
                join_role_id=join_role_id,
                bot_enabled=bot_enabled,
                bot_role_id=bot_role_id,
            ),
            timeout=5.0,
        )
    except Exception:
        logger.exception("Failed to save autorole config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save autorole config"), 500

    # Antwort analog GET mit Rollennamen
    def role_name(role_id: int | None) -> str | None:
        if not role_id:
            return None
        try:
            r = getattr(guild, "get_role", lambda _id: None)(int(role_id))
            return getattr(r, "name", None)
        except Exception:
            return None

    return jsonify(
        success=True,
        join_role={
            "enabled": bool(saved.get("join_enabled")),
            "role_id": str(saved.get("join_role_id")) if saved.get("join_role_id") else None,
            "role_name": role_name(saved.get("join_role_id")),
        },
        bot_role={
            "enabled": bool(saved.get("bot_enabled")),
            "role_id": str(saved.get("bot_role_id")) if saved.get("bot_role_id") else None,
            "role_name": role_name(saved.get("bot_role_id")),
        },
    ), 200


# ---------------------------------------------
# Emojis (Server-Emojis + optionale Standard-Emojis)
# ---------------------------------------------


@api_bp.route("/guilds/<int:guild_id>/emojis", methods=["GET"])
@require_service_auth
def get_guild_emojis(guild_id: int):
    """Liefert ausschließlich die Custom‑Emojis der angegebenen Guild.

    Antwortformat:
    {
      "success": true,
      "server_emojis": [ { id, name, animated, url } ]
    }
    """

    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    def _serialize_discord_emojis(seq) -> list[dict]:
        out = []
        for e in seq or []:
            try:
                emoji_id = int(getattr(e, "id", 0))
                if not emoji_id:
                    continue
                animated = bool(getattr(e, "animated", False))
                ext = "gif" if animated else "png"
                url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}?v=1"
                out.append({
                    "id": str(emoji_id),
                    "name": getattr(e, "name", None),
                    "animated": animated,
                    "url": url,
                })
            except Exception:
                logger.warning("Failed to serialize emoji object from guild %s", guild_id)
                continue
        return out

    # 1) Aus dem Cache lesen
    server_emojis = _serialize_discord_emojis(getattr(guild, "emojis", []) or [])

    # 2) Fallback via IPC: Bot-Prozess befragen, wenn Cache leer ist
    if not server_emojis:
        try:
            try:
                timeout_val = float(os.getenv("ASTRA_EMOJI_FETCH_TIMEOUT", "10"))
            except Exception:
                timeout_val = 10.0

            status_code, data = _ipc_request("/ipc/resources/emojis", {"guild_id": guild_id}, timeout=timeout_val)
            if status_code == 200 and isinstance(data, dict) and data.get("success"):
                seq = data.get("server_emojis") or []
                # Validierung: Liste aus Objekten mit id/name/animated/url
                if isinstance(seq, list):
                    norm = []
                    for e in seq:
                        try:
                            eid = str(e.get("id"))
                            if not eid or eid == "0":
                                continue
                            name = e.get("name")
                            animated = bool(e.get("animated", False))
                            url = e.get("url")
                            if not isinstance(url, str) or not url:
                                # fehlende URL ignorieren
                                ext = "gif" if animated else "png"
                                url = f"https://cdn.discordapp.com/emojis/{eid}.{ext}?v=1"
                            norm.append({"id": eid, "name": name, "animated": animated, "url": url})
                        except Exception:
                            continue
                    server_emojis = norm
                else:
                    logger.warning("IPC emojis handler returned invalid payload for guild %s", guild_id)
            elif status_code == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
                return jsonify(success=False, error="Server not found"), 404
            elif status_code == 401:
                logger.error("IPC unauthorized for emojis; check ASTRA_IPC_KEY")
                return jsonify(success=False, error="IPC unauthorized"), 502
            elif status_code == 504 or (isinstance(data, dict) and data.get("code") == "timeout"):
                return jsonify(success=False, error="Emoji fetch timed out"), 504
            elif status_code >= 500:
                return jsonify(success=False, error="Emoji fetch failed"), 502
            # Falls 200 aber leere Liste: als Erfolg mit leerem Array zurückgeben (Guild hat keine Emojis)
        except Exception:
            logger.exception("IPC request for emojis failed for guild %s", guild_id)
            return jsonify(success=False, error="IPC unavailable"), 502

    return jsonify(success=True, server_emojis=server_emojis), 200


# ---------------------------------------------
# Reaction Roles: Listen, Details, Erstellen, Löschen
# ---------------------------------------------


def _require_guild_and_perm_basic(guild_id: int):
    if not is_bot_ready():
        return None, (jsonify(success=False, error="Service not ready"), 503)

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return None, (jsonify(success=False, error="Missing required parameter: user_id"), 400)
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return None, (jsonify(success=False, error="Invalid user_id format"), 400)

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return None, (jsonify(success=False, error="Server not found"), 404)

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return None, (jsonify(success=False, error="Forbidden: Insufficient permissions"), 403)
    return guild, None


@api_bp.route("/guilds/<int:guild_id>/reactionroles", methods=["GET"])
@require_service_auth
def list_reactionroles(guild_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        items = api_db.run_coro(svc_rr_list(pool, guild_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to list reaction roles for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load reaction roles"), 500

    return jsonify(success=True, panels=items), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>", methods=["GET"])
@require_service_auth
def get_reactionrole_detail(guild_id: int, message_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to fetch reaction role detail for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load reaction role"), 500

    if not detail:
        return jsonify(success=False, error="Panel not found"), 404

    return jsonify(success=True, panel=detail), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles", methods=["POST"])
@require_service_auth
def create_reactionrole(guild_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error

    # Zusätzliche Prüfung: Benutzer muss Manage Roles besitzen (oder Admin/Owner) und darf nur eigene Hierarchie einhalten
    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    user_id = validate_user_id(raw_user_id)
    bot = get_bot_instance()
    if user_id is None or bot is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    live_guild = bot.get_guild(guild_id)
    member = live_guild.get_member(user_id) if live_guild is not None else None
    if member is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    perms = getattr(member, "guild_permissions", None)
    is_admin = bool(getattr(perms, "administrator", False)) if perms else False
    can_manage_roles = bool(getattr(perms, "manage_roles", False)) if perms else False
    is_owner = (getattr(live_guild, "owner_id", None) == getattr(member, "id", None)) if live_guild else False
    if not (is_owner or is_admin or can_manage_roles):
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}
    channel_id = validate_user_id(payload.get("channel_id"))
    style = (payload.get("style") or "").strip().lower()
    embed_title = (payload.get("embed_title") or "").strip()
    embed_description = (payload.get("embed_description") or None)
    embed_color_raw = payload.get("embed_color")
    embed_image = (payload.get("embed_image") or None)
    embed_thumbnail = (payload.get("embed_thumbnail") or None)
    entries = payload.get("entries")

    if not channel_id or not isinstance(style, str) or style not in ("buttons", "select"):
        return jsonify(success=False, error="Invalid input"), 400
    if not embed_title:
        return jsonify(success=False, error="embed_title required"), 400
    if not isinstance(entries, list) or not entries:
        return jsonify(success=False, error="entries required"), 400

    # Channel/Guild Zugehörigkeit prüfen (ohne lokale Bot-Abhängigkeit)
    # Wenn Snapshot als Dict vorliegt, prüfen wir, ob der Kanal in der Guild existiert.
    try:
        if isinstance(guild, dict):
            chans = (guild or {}).get("channels") or []
            ch_ok = any(int(str(c.get("id"))) == int(channel_id) for c in chans if c is not None)
            if not ch_ok:
                return jsonify(success=False, error="Channel does not belong to the guild"), 400
    except Exception:
        # Snapshot-Prüfung ist best effort – Fehler hier blockieren die Erstellung nicht.
        pass

    # Entries validieren (Struktur, Label/Emoji). Die tatsächliche Rollenexistenz/Hierarchie prüft der Bot über IPC.
    role_payload = []
    for e in entries:
        if not isinstance(e, dict):
            return jsonify(success=False, error="Invalid entry format"), 400
        rid = validate_user_id(e.get("role_id"))
        label = (e.get("label") or "").strip()
        emoji = (e.get("emoji") or None)
        if not rid or not label:
            return jsonify(success=False, error="Invalid role entry"), 400
        role_payload.append({"role_id": int(rid), "label": label, "emoji": emoji})

    # Eingehende Bild-URLs sanitisieren (nur http/https mit Host; leere Werte → None)
    try:
        from urllib.parse import urlparse as _urlparse
    except Exception:
        _urlparse = None

    def _is_http_url(val) -> bool:
        if _urlparse is None:
            return False
        try:
            s = str(val).strip()
            if not s:
                return False
            p = _urlparse(s)
            return p.scheme in {"http", "https"} and bool(p.netloc)
        except Exception:
            return False

    def _norm_url(val):
        s = str(val).strip() if val is not None else ""
        return s if _is_http_url(s) else None

    _img_url = _norm_url(embed_image)
    if embed_image and not _img_url:
        try:
            prev = str(embed_image)
        except Exception:
            prev = "<unrepr>"
        logger.warning("RR create API: skip invalid image URL before IPC: %s", prev[:200])
    _thumb_url = _norm_url(embed_thumbnail)
    if embed_thumbnail and not _thumb_url:
        try:
            prev = str(embed_thumbnail)
        except Exception:
            prev = "<unrepr>"
        logger.warning("RR create API: skip invalid thumbnail URL before IPC: %s", prev[:200])

    # Primär über IPC an den Bot veröffentlichen (prozessübergreifend)
    ipc_payload = {
        "guild_id": str(guild_id),
        "channel_id": str(channel_id),
        "style": style,
        "embed_title": embed_title,
        "embed_description": embed_description,
        "embed_color": (f"{int(embed_color_raw):06x}" if isinstance(embed_color_raw, int) else (
            str(embed_color_raw).lower().lstrip('#') if embed_color_raw else None)),
        "embed_image": _img_url,
        "embed_thumbnail": _thumb_url,
        "entries": [
            {"role_id": str(it["role_id"] if isinstance(it["role_id"], int) else it["role_id"]), "label": it["label"],
             "emoji": it["emoji"]}
            for it in role_payload
        ],
    }
    status_code, data = _ipc_request("/ipc/reactionroles/create", ipc_payload, timeout=20.0)
    if status_code == 200 and (data or {}).get("success"):
        message_id = data.get("message_id")
    else:
        # Fallback auf lokale Bot-Bridge, falls Bot im selben Prozess aktiv ist
        try:
            bot_fb = get_bot_instance()
            if bot_fb:
                def _publish_coro():
                    async def _run():
                        rr_cog = bot_fb.get_cog("ReactionRole")
                        if rr_cog is None:
                            raise RuntimeError("ReactionRole cog not available")
                        # Embed-Farbe verarbeiten (hex oder int), falls vorhanden
                        color_val = None
                        try:
                            if isinstance(embed_color_raw, str) and embed_color_raw.strip():
                                s = embed_color_raw.strip().lower().lstrip("#")
                                color_val = int(s, 16)
                            elif isinstance(embed_color_raw, int):
                                color_val = int(embed_color_raw)
                        except Exception:
                            color_val = None

                        embed_kw = {}
                        if color_val is not None:
                            embed_kw["color"] = color_val
                        embed = discord.Embed(title=embed_title, description=embed_description or discord.Embed.Empty,
                                              **embed_kw)
                        # Fallback verwendet dieselbe Sanitization
                        if _thumb_url:
                            try:
                                embed.set_thumbnail(url=_thumb_url)
                            except Exception:
                                logger.debug("RR create fallback: failed to set thumbnail after validation: %r",
                                             _thumb_url)
                        if _img_url:
                            try:
                                embed.set_image(url=_img_url)
                            except Exception:
                                logger.debug("RR create fallback: failed to set image after validation: %r", _img_url)

                        # Channel über Bot holen
                        ch = getattr(bot_fb, "get_channel", lambda _id: None)(int(channel_id))
                        if ch is None:
                            raise RuntimeError("Channel not found")

                        view = await rr_cog.setup_persistent_view(role_payload, style) if asyncio.iscoroutinefunction(
                            rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, style)
                        msg = await ch.send(embed=embed, view=view)
                        try:
                            bot_fb.add_view(view, message_id=msg.id)
                        except Exception:
                            pass
                        return msg.id

                    return _run()

                message_id = submit_bot_task(_publish_coro(), timeout=15.0)
            else:
                # Kein lokaler Bot und IPC fehlgeschlagen → Fehlercode zurückgeben
                code = (data or {}).get("code", "publish_failed")
                if status_code in (400, 403, 404, 409, 410, 503, 504):
                    return _api_error(status_code, code, None)
                return _api_error(500, code, None)
        except FuturesTimeoutError:
            return _api_error(504, "timeout", "Publish timeout")
        except PermissionError:
            return _api_error(403, "permission_denied", "Missing permissions for target channel")
        except Exception as e:
            logger.debug("Bot-bridge RR publish fallback failed", exc_info=True)
            code = (data or {}).get("code", "publish_failed")
            if status_code in (400, 403, 404, 409, 410, 503, 504):
                return _api_error(status_code, code, None)
            return _api_error(500, code, None)

    # In DB eintragen
    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503
    try:
        api_db.run_coro(
            svc_rr_insert(
                pool,
                int(message_id),
                guild_id,
                int(channel_id),
                style,
                embed_title,
                embed_description,
                role_payload,
                embed_color=(f"{int(embed_color_raw):06x}" if isinstance(embed_color_raw, int) else (
                    str(embed_color_raw).lower().lstrip('#') if embed_color_raw else None)),
                embed_image=embed_image,
                embed_thumbnail=embed_thumbnail,
            ),
            timeout=8.0,
        )
    except Exception:
        logger.exception("Failed to insert rr panel into DB; skipping bot message cleanup (no IPC RR delete endpoint)")
        return jsonify(success=False, error="Failed to save panel"), 500

    return jsonify(success=True, message_id=str(message_id)), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>", methods=["PUT"])
@require_service_auth
def update_reactionrole_meta(guild_id: int, message_id: int):
    """Aktualisiert Meta-Daten eines Reaction-Role-Panels (Titel, Beschreibung, Farbe/Bilder, Style) und editiert die Discord-Nachricht.
    Body: beliebige Teilmenge von {embed_title, embed_description, embed_color, embed_image, embed_thumbnail, style}
    """
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error

    # Zusätzliche Prüfung: Benutzer muss Manage Roles besitzen (oder Admin/Owner)
    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    user_id = validate_user_id(raw_user_id)
    bot = get_bot_instance()
    if user_id is None or bot is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    _g_live = bot.get_guild(guild_id)
    member = _g_live.get_member(user_id) if _g_live is not None else None
    if member is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    perms = getattr(member, "guild_permissions", None)
    is_admin = bool(getattr(perms, "administrator", False)) if perms else False
    can_manage_roles = bool(getattr(perms, "manage_roles", False)) if perms else False
    is_owner = (getattr(_g_live, "owner_id", None) == getattr(member, "id", None)) if _g_live else False
    if not (is_owner or is_admin or can_manage_roles):
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}
    allowed = {"embed_title", "embed_description", "embed_color", "embed_image", "embed_thumbnail", "style"}
    update_data = {k: v for k, v in payload.items() if k in allowed}
    if not update_data:
        return jsonify(success=False, error="No updatable fields provided"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    # Detail für Kanal-ID und aktuelle Einträge laden
    try:
        detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to load rr detail before update")
        return jsonify(success=False, error="Failed to load panel"), 500
    if not detail:
        return jsonify(success=False, error="Panel not found"), 404

    # Zuerst DB aktualisieren (best effort)
    try:
        api_db.run_coro(
            svc_rr_update_meta(
                pool,
                guild_id,
                message_id,
                embed_title=update_data.get("embed_title"),
                embed_description=update_data.get("embed_description"),
                embed_color=(str(update_data.get("embed_color")).lower().lstrip('#') if update_data.get(
                    "embed_color") is not None else None),
                embed_image=update_data.get("embed_image"),
                embed_thumbnail=update_data.get("embed_thumbnail"),
                style=update_data.get("style"),
            ),
            timeout=6.0,
        )
    except Exception:
        logger.exception("Failed to update rr meta in DB")
        return jsonify(success=False, error="Failed to update panel"), 500

    # Discord-Nachricht editieren
    bot = get_bot_instance()
    if bot is None:
        return jsonify(success=False, error="Service not ready"), 503
    channel_id = int(detail.get("channel_id"))
    ch = bot.get_channel(channel_id)
    if ch is None:
        return jsonify(success=False, error="Channel not found"), 404

    # Werte für Embed/Style ermitteln (neue Werte oder bestehende aus detail)
    title = update_data.get("embed_title", detail.get("embed_title")) or discord.Embed.Empty
    description = update_data.get("embed_description", detail.get("embed_description"))
    color_val = None
    color_raw = update_data.get("embed_color", detail.get("embed_color"))
    try:
        if isinstance(color_raw, str) and color_raw.strip():
            color_val = int(color_raw.strip().lower().lstrip('#'), 16)
        elif isinstance(color_raw, int):
            color_val = int(color_raw)
    except Exception:
        color_val = None
    embed = discord.Embed(title=title, description=description or discord.Embed.Empty,
                          color=color_val) if color_val is not None else discord.Embed(title=title,
                                                                                       description=description or discord.Embed.Empty)
    thumb = update_data.get("embed_thumbnail", detail.get("embed_thumbnail"))
    img = update_data.get("embed_image", detail.get("embed_image"))
    if thumb:
        try:
            embed.set_thumbnail(url=str(thumb))
        except Exception:
            pass
    if img:
        try:
            embed.set_image(url=str(img))
        except Exception:
            pass

    def _edit_coro():
        async def _run():
            try:
                msg = await ch.fetch_message(int(message_id))
            except Exception:
                return False
            # Style-Wechsel? View neu aufbauen
            view_obj = None
            new_style = update_data.get("style")
            if new_style:
                rr_cog = bot.get_cog("ReactionRole")
                if rr_cog is None:
                    raise RuntimeError("ReactionRole cog not available")
                role_payload = [
                    {"role_id": int(e.get("role_id")), "label": e.get("label"), "emoji": e.get("emoji")}
                    for e in (detail.get("entries") or [])
                ]
                view_obj = await rr_cog.setup_persistent_view(role_payload, new_style) if asyncio.iscoroutinefunction(
                    rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, new_style)
                try:
                    bot.add_view(view_obj, message_id=msg.id)
                except Exception:
                    pass
            await msg.edit(embed=embed, view=view_obj)
            return True

        return _run()

    try:
        ok = submit_bot_task(_edit_coro(), timeout=10.0)
    except FuturesTimeoutError:
        return jsonify(success=False, error="Bot operation timeout"), 504
    except Exception:
        logger.exception("Failed to update rr message")
        return jsonify(success=False, error="Failed to update message"), 500

    if not ok:
        return jsonify(success=False, error="Message not found"), 404
    return jsonify(success=True), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>/entries", methods=["PUT"])
@require_service_auth
def update_reactionrole_entries(guild_id: int, message_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error

    # Zusätzliche Prüfung: Benutzer muss Manage Roles besitzen (oder Admin/Owner)
    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    user_id = validate_user_id(raw_user_id)
    bot = get_bot_instance()
    if user_id is None or bot is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    b_guild_live = bot.get_guild(guild_id)
    member = b_guild_live.get_member(user_id) if b_guild_live is not None else None
    if member is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    perms = getattr(member, "guild_permissions", None)
    is_admin = bool(getattr(perms, "administrator", False)) if perms else False
    can_manage_roles = bool(getattr(perms, "manage_roles", False)) if perms else False
    is_owner = (getattr(b_guild_live, "owner_id", None) == getattr(member, "id", None)) if b_guild_live else False
    if not (is_owner or is_admin or can_manage_roles):
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        return jsonify(success=False, error="entries required"), 400

    bot = get_bot_instance()
    if bot is None:
        return jsonify(success=False, error="Service not ready"), 503
    b_guild = bot.get_guild(guild_id)
    if b_guild is None:
        return jsonify(success=False, error="Server not found"), 404

    role_payload = []
    for e in entries:
        if not isinstance(e, dict):
            return jsonify(success=False, error="Invalid entry format"), 400
        rid = validate_user_id(e.get("role_id"))
        label = (e.get("label") or "").strip()
        emoji = (e.get("emoji") or None)
        if not rid or not label:
            return jsonify(success=False, error="Invalid role entry"), 400
        role = b_guild.get_role(int(rid))
        if role is None:
            return jsonify(success=False, code="role_not_found", error="Rolle existiert nicht auf diesem Server."), 400
        try:
            if role.is_default():
                return jsonify(success=False, code="invalid_role", error="@everyone ist nicht erlaubt."), 400
        except Exception:
            if getattr(role, "name", "@everyone") == "@everyone":
                return jsonify(success=False, code="invalid_role", error="@everyone ist nicht erlaubt."), 400
        if getattr(b_guild, "me", None) and getattr(b_guild.me, "top_role", None):
            try:
                if role >= b_guild.me.top_role:
                    return jsonify(success=False, code="invalid_role",
                                   error="Die ausgewählte Rolle kann nicht verwaltet werden."), 400
            except Exception:
                return jsonify(success=False, code="invalid_role",
                               error="Die ausgewählte Rolle kann nicht verwaltet werden."), 400
        role_payload.append({"role_id": int(rid), "label": label, "emoji": emoji})

    # DB ersetzen
    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503
    try:
        api_db.run_coro(svc_rr_replace_entries(pool, int(message_id), role_payload), timeout=8.0)
    except Exception:
        logger.exception("Failed to replace rr entries in DB")
        return jsonify(success=False, error="Failed to update entries"), 500

    # View in Discord neu bauen
    try:
        detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        detail = None
    if not detail:
        return jsonify(success=False, error="Panel not found"), 404
    channel = bot.get_channel(int(detail.get("channel_id")))
    if channel is None:
        return jsonify(success=False, error="Channel not found"), 404

    def _rebuild_view_coro():
        async def _run():
            try:
                msg = await channel.fetch_message(int(message_id))
            except Exception:
                return False
            rr_cog = bot.get_cog("ReactionRole")
            if rr_cog is None:
                raise RuntimeError("ReactionRole cog not available")
            view_obj = await rr_cog.setup_persistent_view(role_payload,
                                                          detail.get("style")) if asyncio.iscoroutinefunction(
                rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, detail.get("style"))
            try:
                bot.add_view(view_obj, message_id=msg.id)
            except Exception:
                pass
            await msg.edit(view=view_obj)
            return True

        return _run()

    try:
        ok = submit_bot_task(_rebuild_view_coro(), timeout=10.0)
    except FuturesTimeoutError:
        return jsonify(success=False, error="Bot operation timeout"), 504
    except Exception:
        logger.exception("Failed to rebuild rr view")
        return jsonify(success=False, error="Failed to rebuild view"), 500
    if not ok:
        return jsonify(success=False, error="Message not found"), 404
    return jsonify(success=True), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>/refresh", methods=["POST"])
@require_service_auth
def refresh_reactionrole(guild_id: int, message_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error
    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503
    try:
        detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to load rr detail for refresh")
        return jsonify(success=False, error="Failed to load panel"), 500
    if not detail:
        return jsonify(success=False, error="Panel not found"), 404

    bot = get_bot_instance()
    if bot is None:
        return jsonify(success=False, error="Service not ready"), 503
    channel = bot.get_channel(int(detail.get("channel_id")))
    if channel is None:
        return jsonify(success=False, error="Channel not found"), 404

    def _refresh_coro():
        async def _run():
            try:
                msg = await channel.fetch_message(int(message_id))
            except Exception:
                return False
            # Embed neu aufbauen
            color_val = None
            color_raw = detail.get("embed_color")
            try:
                if isinstance(color_raw, str) and color_raw.strip():
                    color_val = int(color_raw.strip().lower().lstrip('#'), 16)
                elif isinstance(color_raw, int):
                    color_val = int(color_raw)
            except Exception:
                color_val = None
            embed = discord.Embed(title=detail.get("embed_title"),
                                  description=detail.get("embed_description") or discord.Embed.Empty,
                                  color=color_val) if color_val is not None else discord.Embed(
                title=detail.get("embed_title"), description=detail.get("embed_description") or discord.Embed.Empty)
            if detail.get("embed_thumbnail"):
                try:
                    embed.set_thumbnail(url=str(detail.get("embed_thumbnail")))
                except Exception:
                    pass
            if detail.get("embed_image"):
                try:
                    embed.set_image(url=str(detail.get("embed_image")))
                except Exception:
                    pass
            # View neu aufbauen
            rr_cog = bot.get_cog("ReactionRole")
            if rr_cog is None:
                raise RuntimeError("ReactionRole cog not available")
            role_payload = [
                {"role_id": int(e.get("role_id")), "label": e.get("label"), "emoji": e.get("emoji")}
                for e in (detail.get("entries") or [])
            ]
            view_obj = await rr_cog.setup_persistent_view(role_payload,
                                                          detail.get("style")) if asyncio.iscoroutinefunction(
                rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, detail.get("style"))
            try:
                bot.add_view(view_obj, message_id=msg.id)
            except Exception:
                pass
            await msg.edit(embed=embed, view=view_obj)
            return True

        return _run()

    try:
        ok = submit_bot_task(_refresh_coro(), timeout=12.0)
    except FuturesTimeoutError:
        return jsonify(success=False, error="Bot operation timeout"), 504
    except Exception:
        logger.exception("Failed to refresh rr message")
        return jsonify(success=False, error="Failed to refresh"), 500
    if not ok:
        return jsonify(success=False, error="Message not found"), 404
    return jsonify(success=True), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>/republish", methods=["POST"])
@require_service_auth
def republish_reactionrole(guild_id: int, message_id: int):
    guild, error = _require_guild_and_perm_basic(guild_id)
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    new_channel_id = validate_user_id(payload.get("channel_id"))
    if not new_channel_id:
        return jsonify(success=False, error="channel_id required"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503
    try:
        detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to load rr detail for republish")
        return jsonify(success=False, error="Failed to load panel"), 500
    if not detail:
        return jsonify(success=False, error="Panel not found"), 404

    bot = get_bot_instance()
    if bot is None:
        return jsonify(success=False, error="Service not ready"), 503
    ch = bot.get_channel(int(new_channel_id))
    if ch is None or getattr(ch, "guild", None) is None or ch.guild.id != guild_id:
        return jsonify(success=False, error="Channel does not belong to the guild"), 400

    # Baue Embed und View aus DB-Detail neu
    color_val = None
    color_raw = detail.get("embed_color")
    try:
        if isinstance(color_raw, str) and color_raw.strip():
            color_val = int(color_raw.strip().lower().lstrip('#'), 16)
        elif isinstance(color_raw, int):
            color_val = int(color_raw)
    except Exception:
        color_val = None
    embed = discord.Embed(title=detail.get("embed_title"),
                          description=detail.get("embed_description") or discord.Embed.Empty,
                          color=color_val) if color_val is not None else discord.Embed(title=detail.get("embed_title"),
                                                                                       description=detail.get(
                                                                                           "embed_description") or discord.Embed.Empty)
    if detail.get("embed_thumbnail"):
        try:
            embed.set_thumbnail(url=str(detail.get("embed_thumbnail")))
        except Exception:
            pass
    if detail.get("embed_image"):
        try:
            embed.set_image(url=str(detail.get("embed_image")))
        except Exception:
            pass
    role_payload = [
        {"role_id": int(e.get("role_id")), "label": e.get("label"), "emoji": e.get("emoji")}
        for e in (detail.get("entries") or [])
    ]

    def _republish_coro():
        async def _run():
            rr_cog = bot.get_cog("ReactionRole")
            if rr_cog is None:
                raise RuntimeError("ReactionRole cog not available")
            view_obj = await rr_cog.setup_persistent_view(role_payload,
                                                          detail.get("style")) if asyncio.iscoroutinefunction(
                rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, detail.get("style"))
            msg = await ch.send(embed=embed, view=view_obj)
            try:
                bot.add_view(view_obj, message_id=msg.id)
            except Exception:
                pass
            return msg.id

        return _run()

    try:
        new_msg_id = submit_bot_task(_republish_coro(), timeout=12.0)
    except FuturesTimeoutError:
        return jsonify(success=False, error="Bot operation timeout"), 504
    except Exception:
        logger.exception("Failed to republish rr message")
        return jsonify(success=False, error="Failed to republish"), 500

    # Alte Nachricht best effort löschen
    old_channel = bot.get_channel(int(detail.get("channel_id")))

    def _delete_old():
        async def _run():
            try:
                if old_channel:
                    m = await old_channel.fetch_message(int(message_id))
                    await m.delete()
            except Exception:
                pass

        return _run()

    try:
        submit_bot_task(_delete_old(), timeout=6.0)
    except Exception:
        pass

    # DB aktualisieren
    try:
        api_db.run_coro(svc_rr_update_msg_ch(pool, guild_id, int(message_id), int(new_msg_id), int(new_channel_id)),
                        timeout=6.0)
    except Exception:
        logger.exception("Failed to update rr DB after republish")
        return jsonify(success=False, error="Failed to finalize republish"), 500

    return jsonify(success=True, message_id=str(new_msg_id), channel_id=str(new_channel_id)), 200


@api_bp.route("/guilds/<int:guild_id>/reactionroles/<int:message_id>", methods=["DELETE"])
@require_service_auth
def delete_reactionrole(guild_id: int, message_id: int):
    # Benutzer ermitteln und Berechtigungen prüfen (nicht überspringen)
    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return jsonify(success=False, error="Missing required parameter: user_id"), 400
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    # Guild bevorzugt über Live‑Bot auflösen, dann über Snapshot‑Cache
    bot = get_bot_instance()
    live_guild = getattr(bot, "get_guild", lambda _id: None)(guild_id) if bot is not None else None
    guild = live_guild or get_guild_cache().get(guild_id)
    if not guild:
        try:
            _cache = get_guild_cache()
            _cache_count = len(_cache)
            _in_cache = guild_id in _cache
            _bot_is_none = bot is None
            logger.info(
                "[Diag][RR-DELETE] Guild not found: guild_id=%s | cache_count=%s | in_cache=%s | bot_none=%s",
                guild_id,
                _cache_count,
                _in_cache,
                _bot_is_none,
            )
        except Exception:
            logger.debug("[Diag][RR-DELETE] Diagnose-Logging fehlgeschlagen", exc_info=True)
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403
    # Zusätzlich: Manage Roles (oder Admin/Owner) verlangen
    if isinstance(guild, discord.Guild):
        member = guild.get_member(user_id)
        perms = getattr(member, "guild_permissions", None) if member else None
        is_admin = bool(getattr(perms, "administrator", False)) if perms else False
        can_manage_roles = bool(getattr(perms, "manage_roles", False)) if perms else False
        is_owner = (getattr(guild, "owner_id", None) == getattr(member, "id", None)) if member else False
        if not (is_owner or is_admin or can_manage_roles):
            return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    # Optional: Discord‑Nachricht löschen (best effort), unabhängig von DB‑Löschung
    # Versuche, die Nachricht zu löschen (best effort)
    if bot is not None:
        ch = None
        try:
            pool = api_db.get_pool()
            if pool is not None:
                detail = api_db.run_coro(svc_rr_detail(pool, guild_id, message_id), timeout=5.0)
                if detail:
                    ch = bot.get_channel(int(detail.get("channel_id")))
        except Exception:
            ch = None

        if ch is not None:
            def _delete_msg():
                async def _run():
                    try:
                        m = await ch.fetch_message(int(message_id))
                        await m.delete()
                    except Exception:
                        pass

                return _run()

            try:
                submit_bot_task(_delete_msg(), timeout=6.0)
            except Exception:
                pass

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503
    try:
        deleted = api_db.run_coro(svc_rr_delete(pool, guild_id, message_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to delete rr panel from DB")
        return jsonify(success=False, error="Failed to delete panel"), 500

    if deleted <= 0:
        return jsonify(success=False, error="Panel not found"), 404
    return jsonify(success=True, deleted=int(deleted)), 200


# ---------------------------------------------
# Ticketsystem: Konfiguration, Panels, Status, Log
# ---------------------------------------------


async def _load_ticket_config_async(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT autoclose_hours, remind_minutes, reopen_hours, ping_throttle_minutes FROM ticket_config WHERE guildID=%s",
                (guild_id,),
            )
            row = await cur.fetchone()
            if not row:
                # Keine Anlage hier; Bot legt bei Bedarf an. Defaults wie im Bot:
                return {
                    "autoclose_hours": 0,
                    "remind_minutes": 0,
                    "reopen_hours": 24,
                    "ping_throttle_minutes": 0,
                }
            return {
                "autoclose_hours": int(row[0] or 0),
                "remind_minutes": int(row[1] or 0),
                "reopen_hours": int(row[2] or 0),
                "ping_throttle_minutes": int(row[3] or 0),
            }


async def _save_ticket_config_async(pool, guild_id: int, payload: dict) -> None:
    # Nur bekannte Felder zulassen
    allowed = ("autoclose_hours", "remind_minutes", "reopen_hours", "ping_throttle_minutes")
    fields = []
    vals: list[int] = []
    for k in allowed:
        if k in payload and payload[k] is not None:
            fields.append(f"{k}=%s")
            vals.append(int(payload[k]))
    if not fields:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Sicherstellen, dass Datensatz existiert
            await cur.execute("INSERT IGNORE INTO ticket_config (guildID) VALUES (%s)", (guild_id,))
            vals.append(guild_id)
            q = f"UPDATE ticket_config SET {', '.join(fields)} WHERE guildID=%s"
            await cur.execute(q, tuple(vals))


@api_bp.route("/tickets/config/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_ticket_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        cfg = api_db.run_coro(_load_ticket_config_async(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load ticket config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load ticket config"), 500

    return jsonify(success=True, config=cfg), 200


@api_bp.route("/tickets/config/<int:guild_id>", methods=["PUT"])
@require_service_auth
@rate_limit(scope="tickets_config_put", limit=30, per_seconds=60)
def put_ticket_config(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    payload = request.get_json(silent=True) or {}
    # Validierung
    allowed = ("autoclose_hours", "remind_minutes", "reopen_hours", "ping_throttle_minutes")
    for k, v in list(payload.items()):
        if k not in allowed:
            return _api_error(400, "unsupported_field", f"Unsupported field: {k}")
        try:
            if v is not None:
                iv = int(v)
                if iv < 0:
                    return _api_error(400, "invalid_field_value", f"Invalid value for {k}")
        except Exception:
            return _api_error(400, "invalid_field_value", f"Invalid value for {k}")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    try:
        api_db.run_coro(_save_ticket_config_async(pool, guild_id, payload), timeout=7.0)
        cfg = api_db.run_coro(_load_ticket_config_async(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to save ticket config")
        return _api_error(500, "save_failed", "Failed to save ticket config")

    return jsonify(success=True, config=cfg), 200


async def _fetch_ticket_panels_async(pool, guild_id: int):
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Versuche, panel_key, panelMsgID und description zu lesen
            try:
                await cur.execute(
                    "SELECT channelID, categoryID, roleID, thema, panelMsgID, description, panel_key FROM ticketsystem WHERE guildID=%s",
                    (guild_id,),
                )
                rows = await cur.fetchall()
                return [
                    {
                        "channel_id": str(r[0]),
                        "category_id": str(r[1]) if r[1] is not None else None,
                        "role_id": str(r[2]) if r[2] is not None else None,
                        "thema": r[3] or "",
                        "panel_message_id": str(r[4]) if (len(r) > 4 and r[4] is not None) else None,
                        "description": r[5] or "" if len(r) > 5 else "",
                        "panel_key": r[6] if len(r) > 6 else None,
                    }
                    for r in rows
                ]
            except Exception:
                # Fallback falls panel_key noch fehlt (während der Migration)
                try:
                    await cur.execute(
                        "SELECT channelID, categoryID, roleID, thema, panelMsgID, description FROM ticketsystem WHERE guildID=%s",
                        (guild_id,),
                    )
                    rows = await cur.fetchall()
                    return [
                        {
                            "channel_id": str(r[0]),
                            "category_id": str(r[1]) if r[1] is not None else None,
                            "role_id": str(r[2]) if r[2] is not None else None,
                            "thema": r[3] or "",
                            "panel_message_id": str(r[4]) if (len(r) > 4 and r[4] is not None) else None,
                            "description": r[5] or "" if len(r) > 5 else "",
                            "panel_key": None,
                        }
                        for r in rows
                    ]
                except Exception:
                    # Minimaler Fallback
                    await cur.execute(
                        "SELECT channelID, categoryID, roleID, thema FROM ticketsystem WHERE guildID=%s",
                        (guild_id,),
                    )
                    rows = await cur.fetchall()
                    return [
                        {
                            "channel_id": str(r[0]),
                            "category_id": str(r[1]) if r[1] is not None else None,
                            "role_id": str(r[2]) if r[2] is not None else None,
                            "thema": r[3] or "",
                            "panel_message_id": None,
                            "description": "",
                            "panel_key": None,
                        }
                        for r in rows
                    ]


@api_bp.route("/tickets/panels/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_ticket_panels(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        panels = api_db.run_coro(_fetch_ticket_panels_async(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load ticket panels for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load panels"), 500

    # Optional: Kanal-/Kategorie-/Rollen‑Namen aus Cache anreichern
    channels = guild.get("channels") or []
    roles = guild.get("roles") or []
    ch_map = {int(c.get("id")): c for c in channels if c.get("id")}
    role_map = {int(r.get("id")): r for r in roles if r.get("id")}
    for p in panels:
        ch = ch_map.get(p["channel_id"]) if isinstance(ch_map, dict) else None
        cat = ch_map.get(p["category_id"]) if isinstance(ch_map, dict) and p.get("category_id") else None
        rr = role_map.get(p["role_id"]) if isinstance(role_map, dict) and p.get("role_id") else None
        if ch:
            p["channel_name"] = ch.get("name")
        if cat:
            p["category_name"] = cat.get("name")
        if rr:
            p["role_name"] = rr.get("name")

    return jsonify(success=True, count=len(panels), panels=panels), 200


@api_bp.route("/tickets/panels/<int:guild_id>/publish", methods=["POST"])
@require_service_auth
@rate_limit(scope="tickets_publish", limit=5, per_seconds=60)
def publish_ticket_panel(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    payload = request.get_json(silent=True) or {}

    # Dashboard-Kompatibilität: support_role_id auf role_id normalisieren
    if "role_id" not in payload and "support_role_id" in payload:
        payload["role_id"] = payload["support_role_id"]

    required_fields = (
        "channel_id",
        "category_id",
        "role_id",
        "title",
        "description"
    )
    for f in required_fields:
        if f not in payload:
            return _api_error(400, "missing_field", f"Missing field: {f}")
    try:
        channel_id = int(str(payload.get("channel_id")).strip())
        category_id = int(str(payload.get("category_id")).strip())
        role_id = int(str(payload.get("role_id")).strip())
        title = str(payload.get("title")).strip()
        description = str(payload.get("description") or "").strip()
        if not title:
            return _api_error(400, "invalid_title", "Title must not be empty")
        # Längenbegrenzung
        if len(title) > 256:
            return _api_error(400, "title_too_long", "Title exceeds 256 characters")
        if len(description) > 4000:
            return _api_error(400, "description_too_long", "Description exceeds 4000 characters")
    except Exception:
        return _api_error(400, "invalid_payload", "Invalid payload values")

    # Bereits veröffentlicht? Optional verhindern (ohne force)
    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")
    try:
        panels = api_db.run_coro(_fetch_ticket_panels_async(pool, guild_id), timeout=5.0)
        existing = next((p for p in panels if int(p["channel_id"]) == channel_id), None)
        if existing and existing.get("panel_message_id"):
            return _api_error(409, "already_published", "Panel already published")
    except Exception:
        logger.exception("Failed to check existing panel")

    # Idempotenz: parallele Anfragen verhindern
    if _is_publish_in_progress(guild_id, channel_id):
        return _api_error(409, "publish_in_progress", "Another publish is in progress")
    _mark_publish_state(guild_id, channel_id, "in_progress")
    # Primär über lokalen IPC callen (prozessübergreifend)
    status_code, data = _ipc_request(
        "/ipc/panel/publish",
        {
            "guild_id": str(guild_id),
            "channel_id": str(channel_id),
            "category_id": str(category_id),
            "role_id": str(role_id),
            "title": title,
            "description": description,
        },
        timeout=15.0,
    )
    if status_code == 200 and data.get("success"):
        _mark_publish_state(guild_id, channel_id, "succeeded", data)
        return jsonify(
            success=True,
            status=data.get("status", "published"),
            channel_id=data.get("channel_id"),
            message_id=data.get("message_id"),
        ), 200

    # Fallback: gleiche Prozess-Bridge falls Bot hier läuft
    try:
        bot_fb = get_bot_instance()
        if bot_fb:
            result = submit_bot_task(
                api_publish_ticket_panel(
                    bot_fb,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    category_id=category_id,
                    role_id=role_id,
                    title=title,
                    description=description,
                ),
                timeout=15.0,
            )
            _mark_publish_state(guild_id, channel_id, "succeeded", result)
            return jsonify(success=True, published=result), 200
    except FuturesTimeoutError:
        _mark_publish_state(guild_id, channel_id, "failed")
        return _api_error(504, "timeout", "Publish timeout")
    except PermissionError:
        _mark_publish_state(guild_id, channel_id, "failed")
        return _api_error(403, "permission_denied", "Missing permissions for target channel")
    except Exception:
        logger.debug("Bot-bridge publish fallback failed", exc_info=True)

    _mark_publish_state(guild_id, channel_id, "failed")
    code = (data or {}).get("code", "publish_failed")
    if status_code in (400, 403, 404, 409, 410, 503, 504):
        return _api_error(status_code, code, None)
    return _api_error(500, code, None)


@api_bp.route("/tickets/panels/<int:guild_id>/<int:channel_id>/update", methods=["PUT"])
@require_service_auth
@rate_limit(scope="tickets_update", limit=10, per_seconds=60)
def update_ticket_panel(guild_id: int, channel_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    payload = request.get_json(silent=True) or {}
    title = payload.get("title")
    description = payload.get("description")
    if title is None and description is None:
        return _api_error(400, "empty_update", "No fields to update")
    if title is not None and not str(title).strip():
        return _api_error(400, "invalid_title", "Title must not be empty")
    if title is not None and len(str(title)) > 256:
        return _api_error(400, "title_too_long", "Title exceeds 256 characters")
    if description is not None and len(str(description)) > 4000:
        return _api_error(400, "description_too_long", "Description exceeds 4000 characters")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")
    try:
        panels = api_db.run_coro(_fetch_ticket_panels_async(pool, guild_id), timeout=5.0)
        existing = next((p for p in panels if int(p["channel_id"]) == channel_id), None)
        if not existing or not existing.get("panel_message_id"):
            return _api_error(404, "not_published", "No published panel found")
        message_id = int(existing.get("panel_message_id"))
    except Exception:
        logger.exception("Failed to load panel for update")
        return _api_error(500, "load_failed", "Failed to load panel")

    # Primär über IPC updaten
    status_code, data = _ipc_request(
        "/ipc/panel/update",
        {
            "guild_id": str(guild_id),
            "channel_id": str(channel_id),
            "message_id": str(message_id),
            "title": title,
            "description": description,
        },
        timeout=15.0,
    )
    if status_code == 200 and data.get("success"):
        return jsonify(success=True, status=data.get("status", "updated")), 200

    # Fallback: Bot-Bridge (gleicher Prozess)
    try:
        result = submit_bot_task(
            api_update_ticket_panel(
                get_bot_instance(),
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                title=title,
                description=description,
            ),
            timeout=15.0,
        )
        return jsonify(success=True, updated=result), 200
    except FuturesTimeoutError:
        return _api_error(504, "timeout", "Update timeout")
    except FileNotFoundError:
        return _api_error(410, "gone", "Panel message not found")
    except Exception:
        logger.debug("Bot-bridge update fallback failed", exc_info=True)
        code = (data or {}).get("code", "update_failed")
        if status_code in (400, 403, 404, 409, 410, 503, 504):
            return _api_error(status_code, code, None)
        return _api_error(500, code, None)


@api_bp.route("/tickets/panels/<int:guild_id>/status", methods=["GET"])
@require_service_auth
def get_ticket_panel_status(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    try:
        panels = api_db.run_coro(_fetch_ticket_panels_async(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load panels for status (guild %s)", guild_id)
        return jsonify(success=False, error="Failed to load panels"), 500

    # Basis-Status ohne Live-REST-Checks (keine zweite Discord-Implementierung)
    def _status_of(p):
        if p.get("panel_message_id"):
            return "published"
        return "not_published"

    for p in panels:
        p["status"] = _status_of(p)

    return jsonify(success=True, count=len(panels), panels=panels), 200


@api_bp.route("/tickets/panels/<int:guild_id>/<int:channel_id>/config", methods=["PUT"])
@require_service_auth
@rate_limit(scope="tickets_panel_config_put", limit=20, per_seconds=60)
def put_ticket_panel_config(guild_id: int, channel_id: int):
    """Aktualisiert Panel-Konfiguration. Unterstützt Textänderungen, Thema, Rolle, Kategorie
    sowie optionales Verschieben in einen neuen Zielkanal (Move-Flow).
    """
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    payload = request.get_json(silent=True) or {}
    # Erlaubte Felder
    allowed = {"title", "description", "thema", "role_id", "category_id", "new_channel_id"}
    for k in payload.keys():
        if k not in allowed:
            return _api_error(400, "unsupported_field", f"Unsupported field: {k}")

    title = payload.get("title")
    description = payload.get("description")
    thema = payload.get("thema")
    role_id = payload.get("role_id")
    category_id = payload.get("category_id")
    new_channel_id = payload.get("new_channel_id")

    # Text-Validierung
    if title is not None:
        if not str(title).strip():
            return _api_error(400, "invalid_title", "Title must not be empty")
        if len(str(title)) > 256:
            return _api_error(400, "title_too_long", "Title exceeds 256 characters")
    if description is not None and len(str(description)) > 4000:
        return _api_error(400, "description_too_long", "Description exceeds 4000 characters")

    # IDs parsen (optional)
    try:
        role_id_int = int(str(role_id)) if role_id is not None else None
        category_id_int = int(str(category_id)) if category_id is not None else None
        new_channel_id_int = int(str(new_channel_id)) if new_channel_id is not None else None
    except Exception:
        return _api_error(400, "invalid_payload", "Invalid id values")

    # Bestehendes Panel laden
    try:
        panels = api_db.run_coro(_fetch_ticket_panels_async(pool, guild_id), timeout=5.0)
        existing = next((p for p in panels if int(p["channel_id"]) == channel_id), None)
        if not existing:
            return _api_error(404, "panel_not_found", "Panel not found")
        existing_msg_id = existing.get("panel_message_id")
    except Exception:
        logger.exception("Failed to load panel for config update")
        return _api_error(500, "load_failed", "Failed to load panel")

    if new_channel_id_int is not None:
        # Channel-Zugehörigkeit über den IPC-Server des Bot-Prozesses prüfen.
        sc, ipc_data = _ipc_request(
            "/ipc/resources/channels",
            {"guild_id": str(guild_id)},
            timeout=8.0,
        )

        if sc != 200 or not ipc_data.get("success"):
            logger.error(
                "Ticket panel move: IPC channel validation failed "
                "(guild_id=%s, status=%s, response=%s)",
                guild_id,
                sc,
                ipc_data,
            )
            return _api_error(
                502,
                "channel_validation_unavailable",
                "Could not validate target channel",
            )

        channels = ipc_data.get("channels", [])

        belongs = any(
            str(channel.get("id")) == str(new_channel_id_int)
            for channel in channels
            if isinstance(channel, dict)
        )

        if not belongs:
            return _api_error(
                400,
                "invalid_channel",
                "Channel does not belong to the guild",
            )

    # DB-Update-Helfer für ticketsystem (thema/roleID/categoryID/channelID)
    async def _update_panel_row(pool, guild_id: int, channel_id_old: int, updates: dict):
        sets = []
        vals = []
        for k, v in updates.items():
            sets.append(f"{k}=%s")
            vals.append(v)
        vals.extend([guild_id, channel_id_old])
        q = f"UPDATE ticketsystem SET {', '.join(sets)} WHERE guildID=%s AND channelID=%s"
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(q, tuple(vals))

    # 1) Falls reines Textupdate (kein Move): Bot-Update auf bestehender Message
    if new_channel_id_int is None:
        # Optional: thema in DB aktualisieren, role/category anpassen
        updates = {}
        if thema is not None:
            updates["thema"] = str(thema)
        if description is not None:
            updates["description"] = str(description)
        if role_id_int is not None:
            updates["roleID"] = role_id_int
        if category_id_int is not None:
            updates["categoryID"] = category_id_int
        if updates:
            try:
                api_db.run_coro(_update_panel_row(api_db.get_pool(), guild_id, channel_id, updates), timeout=5.0)
            except Exception:
                logger.exception("Failed to update panel row (text config)")
                return _api_error(500, "save_failed", "Failed to save panel configuration")

        # Panel-Text via IPC aktualisieren (nur wenn title/description gesetzt)
        if title is not None or description is not None:
            if not existing_msg_id:
                return _api_error(404, "not_published", "No published panel found")
            sc, data = _ipc_request(
                "/ipc/panel/update",
                {
                    "guild_id": str(guild_id),
                    "channel_id": str(channel_id),
                    "message_id": str(int(existing_msg_id)),
                    "title": title,
                    "description": description,
                },
                timeout=15.0,
            )
            if sc != 200 or not data.get("success"):
                code = (data or {}).get("code", "update_failed")
                if sc in (400, 403, 404, 409, 410, 503, 504):
                    return _api_error(sc, code, None)
                return _api_error(500, code, None)
        return jsonify(success=True, status="updated"), 200

    # 2) Move-Flow (with new_channel_id)
    if new_channel_id_int == channel_id:
        # Kein echter Move, behandle wie Text/Meta-Update
        return jsonify(success=True, status="no_move"), 200

    if not existing_msg_id:
        return _api_error(404, "not_published", "No published panel to move")

    # IPC: sichere Verschiebung (neu posten → speichern → alt löschen)
    sc, data = _ipc_request(
        "/ipc/panel/move",
        {
            "guild_id": str(guild_id),
            "old_channel_id": str(channel_id),
            "old_message_id": str(int(existing_msg_id)),
            "new_channel_id": str(new_channel_id_int),
            "category_id": str(category_id_int) if category_id_int is not None else None,
            "role_id": str(role_id_int) if role_id_int is not None else None,
            "title": title if title is not None else (thema or existing.get("thema") or "Ticket"),
            "description": description if description is not None else "",
        },
        timeout=20.0,
    )
    if sc != 200 or not data.get("success"):
        code = (data or {}).get("code", "move_failed")
        if sc in (400, 403, 404, 409, 410, 503, 504):
            return _api_error(sc, code, None)
        return _api_error(500, code, None)

    # DB: Metadaten für neue Kanalzeile aktualisieren (falls vorhanden) und alte Zeile entfernen,
    # um doppelte Einträge zu vermeiden. Die neue Zeile wurde durch Publish bereits angelegt/aktualisiert.
    try:
        # Neue Panel-Zeile ggf. mit gewünschter Meta überschreiben
        new_updates = {}
        if thema is not None:
            new_updates["thema"] = str(thema)
        if description is not None:
            new_updates["description"] = str(description)
        if role_id_int is not None:
            new_updates["roleID"] = role_id_int
        if category_id_int is not None:
            new_updates["categoryID"] = category_id_int
        if new_updates:
            # Update anhand der neuen channelID
            async def _update_new_row(pool, guild_id: int, channel_id_new: int, updates: dict):
                sets = []
                vals = []
                for k, v in updates.items():
                    sets.append(f"{k}=%s")
                    vals.append(v)
                vals.extend([guild_id, channel_id_new])
                q2 = f"UPDATE ticketsystem SET {', '.join(sets)} WHERE guildID=%s AND channelID=%s"
                async with pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(q2, tuple(vals))

            api_db.run_coro(_update_new_row(api_db.get_pool(), guild_id, new_channel_id_int, new_updates), timeout=5.0)

        # Alte Panel-Zeile entfernen
        async def _delete_old_row(pool, guild_id: int, channel_id_old: int):
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM ticketsystem WHERE guildID=%s AND channelID=%s",
                                      (guild_id, channel_id_old))

        api_db.run_coro(_delete_old_row(api_db.get_pool(), guild_id, channel_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to persist panel move updates")
        # Hinweis: Neue Nachricht existiert bereits – alter Zustand bleibt; als Teilfehler melden
        return jsonify(success=True, status="moved_db_update_failed", channel_id=data.get("channel_id"),
                       message_id=data.get("message_id")), 200

    return jsonify(success=True, status=data.get("status", "moved"), channel_id=data.get("channel_id"),
                   message_id=data.get("message_id")), 200


@api_bp.route("/tickets/panels/<int:guild_id>/<string:panel_key>", methods=["DELETE"])
@require_service_auth
@rate_limit(scope="tickets_panel_delete", limit=10, per_seconds=60)
def delete_ticket_panel_by_key(guild_id: int, panel_key: str):
    """
    Zentraler Endpunkt zum vollständigen Löschen eines Panels via panel_key.
    Nutzt die neue Bot-Funktion 'delete_panel_completely' via IPC.
    """
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    # IPC-Request an den Bot senden
    sc, data = _ipc_request(
        "/ipc/panel/delete_complete",
        {
            "guild_id": str(guild_id),
            "panel_key": panel_key,
        },
        timeout=30.0,  # Kann länger dauern, da viele Channels/Nachrichten gelöscht werden
    )

    if sc == 200 and (data or {}).get("success"):
        return jsonify(success=True, **data), 200

    if sc == 404:
        return _api_error(404, "panel_not_found", "Panel not found")

    if sc == 502 or (data or {}).get("code") == "ipc_unavailable":
        return _api_error(503, "service_unavailable", "Bot IPC not reachable")

    return _api_error(sc if sc != 200 else 500, (data or {}).get("code", "delete_failed"), None)


@api_bp.route(
    "/tickets/panels/<int:guild_id>/<int:channel_id>/<int:message_id>",
    methods=["DELETE"],
)
@require_service_auth
@rate_limit(scope="tickets_panel_delete", limit=10, per_seconds=60)
def delete_ticket_panel_by_message(guild_id: int, channel_id: int, message_id: int):
    """
    Löscht ein Ticket-Panel anhand seiner Guild-, Channel- und Message-ID.
    Ermittelt den panel_key und verwendet anschließend die zentrale IPC-Löschung.
    """
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    # panel_key anhand der übergebenen Panel-IDs aus der Datenbank ermitteln.
    async def _fetch_panel_key(pool):
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT panel_key
                    FROM ticketsystem
                    WHERE guildID = %s
                      AND channelID = %s
                      AND panelMsgID = %s
                    LIMIT 1
                    """,
                    (guild_id, channel_id, message_id),
                )
                return await cur.fetchone()

    try:
        row = api_db.run_coro(
            _fetch_panel_key(api_db.get_pool()),
            timeout=5.0,
        )
    except Exception:
        logger.exception("Failed to look up ticket panel by message")
        return _api_error(500, "database_error", "Failed to find panel")

    if not row or not row[0]:
        return _api_error(404, "panel_not_found", "Panel not found")

    panel_key = str(row[0])

    # Dieselbe zentrale Löschfunktion wie beim bestehenden panel_key-Endpunkt.
    sc, data = _ipc_request(
        "/ipc/panel/delete_complete",
        {
            "guild_id": str(guild_id),
            "panel_key": panel_key,
        },
        timeout=30.0,
    )

    if sc == 200 and (data or {}).get("success"):
        return jsonify(data), 200

    if sc == 404:
        return _api_error(404, "panel_not_found", "Panel not found")

    if sc == 502 or (data or {}).get("code") == "ipc_unavailable":
        return _api_error(503, "service_unavailable", "Bot IPC not reachable")

    return _api_error(
        sc if sc != 200 else 500,
        (data or {}).get("code", "delete_failed"),
        None,
    )


async def _fetch_open_tickets_async(pool, guild_id: int):
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT channelID, msgID, opened, claimed, time FROM ticketsystem_channels WHERE guildID=%s",
                (guild_id,),
            )
            rows = await cur.fetchall()
            data = []
            for r in rows:
                opened_val = None
                try:
                    opened_val = str(r[2]) if r[2] is not None else None
                except Exception:
                    opened_val = None
                claimed_raw = r[3]
                try:
                    claimed_val = None if (claimed_raw is None or str(claimed_raw) == "Not Set") else int(claimed_raw)
                except Exception:
                    claimed_val = None
                data.append({
                    "channel_id": str(r[0]),
                    "message_id": str(r[1]),
                    "opened_by": opened_val,
                    "claimed_by": claimed_val,
                    "opened_at": r[4],  # formatierte Zeit aus Bot-Logik
                })
            return data


@api_bp.route("/tickets/status/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_ticket_status(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        tickets = api_db.run_coro(_fetch_open_tickets_async(pool, guild_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to load open tickets for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load ticket status"), 500

    return jsonify(success=True, count=len(tickets), open_tickets=tickets), 200


async def _get_ticketlog_config_async(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT channelID, COALESCE(status, 1) FROM ticketlog WHERE guildID=%s AND panel_key IS NULL",
                (guild_id,))
            row = await cur.fetchone()
            if not row:
                return {"channel_id": None, "status": 1}
            return {"channel_id": (int(row[0]) if row[0] is not None else None),
                    "status": int(row[1]) if row[1] is not None else 1}


async def _set_ticketlog_config_async(pool, guild_id: int, channel_id: int | None, status: int | None = None):
    st = 1 if status is None else (1 if int(status) != 0 else 0)
    async with pool.acquire() as conn:
        await conn.begin()
        try:
            async with conn.cursor() as cur:
                # Da kein Unique Key/Index existiert, nutzen wir DELETE + INSERT für panel_key IS NULL
                await cur.execute("DELETE FROM ticketlog WHERE guildID=%s AND panel_key IS NULL", (guild_id,))
                if channel_id is not None:
                    await cur.execute(
                        "INSERT INTO ticketlog (guildID, channelID, status, panel_key) VALUES (%s, %s, %s, NULL)",
                        (guild_id, channel_id, st))
                else:
                    await cur.execute(
                        "INSERT INTO ticketlog (guildID, channelID, status, panel_key) VALUES (%s, NULL, %s, NULL)",
                        (guild_id, st))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise


@api_bp.route("/tickets/log/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_ticketlog(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    try:
        cfg = api_db.run_coro(_get_ticketlog_config_async(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load ticketlog")
        return _api_error(500, "load_failed", "Failed to load ticket log")

    return jsonify(success=True, channelId=(str(cfg.get("channel_id")) if cfg.get("channel_id") else None),
                   status=int(cfg.get("status", 1))), 200


@api_bp.route("/tickets/log/<int:guild_id>", methods=["PUT"])
@require_service_auth
@rate_limit(scope="tickets_log_put", limit=15, per_seconds=60)
def put_ticketlog(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    payload = request.get_json(silent=True) or {}
    raw_channel_id = payload.get("channel_id")
    try:
        channel_id = int(str(raw_channel_id).strip()) if raw_channel_id is not None else None
        if channel_id is not None and channel_id <= 0:
            raise ValueError()
    except Exception:
        return _api_error(400, "invalid_channel_id", "Invalid channel_id")

    # Optional: status
    raw_status = payload.get("status")
    status_flag: int | None = None
    if raw_status is not None:
        try:
            status_flag = 1 if int(raw_status) != 0 else 0
        except Exception:
            return _api_error(400, "invalid_status", "Invalid status")

    # Ggf. verifizieren, dass Kanal zur Guild gehört (falls im Snapshot enthalten)
    channels = guild.get("channels") if isinstance(guild, dict) else []
    if channel_id is not None and isinstance(channels, list) and channels:
        in_guild = any(validate_user_id(c.get("id")) == channel_id for c in channels)
        if not in_guild:
            return _api_error(400, "invalid_channel", "Channel does not belong to the guild")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    try:
        api_db.run_coro(_set_ticketlog_config_async(pool, guild_id, channel_id, status_flag), timeout=5.0)
    except Exception:
        logger.exception("Failed to save ticketlog")
        return _api_error(500, "save_failed", "Failed to save ticket log")

    return jsonify(success=True), 200


@api_bp.route("/tickets/log/<int:guild_id>", methods=["DELETE"])
@require_service_auth
@rate_limit(scope="tickets_log_delete", limit=10, per_seconds=60)
def delete_ticketlog(guild_id: int):
    if not is_bot_ready():
        return _api_error(503, "service_unavailable", "Service not ready")

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return _api_error(400, "invalid_user_id", "Invalid user_id format")

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return _api_error(404, "server_not_found", "Server not found")

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return _api_error(403, "permission_denied", "Forbidden")

    pool = api_db.get_pool()
    if pool is None:
        return _api_error(503, "service_unavailable", "Service temporarily unavailable")

    try:
        api_db.run_coro(_set_ticketlog_config_async(pool, guild_id, None, None), timeout=5.0)
    except Exception:
        logger.exception("Failed to delete ticketlog")
        return _api_error(500, "delete_failed", "Failed to delete ticket log")

    return jsonify(success=True), 200


@api_bp.route("/moderation/modlog/<int:guild_id>", methods=["DELETE"])
@require_service_auth
@rate_limit(scope="modlog_delete", limit=15, per_seconds=60)
def delete_modlog(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        api_db.run_coro(svc_set_modlog_cfg(pool, guild_id, None, None), timeout=5.0)
    except Exception:
        return jsonify(success=False, error="Failed to delete modlog config"), 500

    return jsonify(success=True), 200


# ---------------------------------------------
# Guild Personalization (Nickname, Avatar, Banner)
# ---------------------------------------------


async def _apply_guild_nickname_async(guild_id: int, nickname: str | None) -> dict:
    """Delegiert die Nickname-Änderung an den Bot-Prozess via IPC."""
    action = "reset" if nickname is None else "set"
    status, data = _ipc_request(
        "/ipc/profile/nickname",
        {"guild_id": int(guild_id), "action": action, "nickname": nickname},
        timeout=6.0,
    )
    if status == 200 and isinstance(data, dict):
        # Erwartete Form: {success, applied, error}
        return {"applied": bool(data.get("applied")), "error": data.get("error")}
    # Fehlerfälle in generisches Schema gießen
    err = data.get("code") if isinstance(data, dict) else "ipc_error"
    if err == "timeout":
        return {"applied": False, "error": "IPC timeout"}
    if err == "unauthorized":
        return {"applied": False, "error": "IPC unauthorized"}
    return {"applied": False, "error": "IPC unavailable"}


async def _apply_guild_avatar_async(guild_id: int, avatar_bytes: bytes | None) -> dict:
    """Delegiert das Setzen/Zurücksetzen des Guild-Avatars via IPC."""
    # Testmodus: Discord-Aufrufe vollständig unterdrücken
    if _is_test_no_discord():
        logger.info("[TEST] Skip Discord avatar update for guild %s (test mode active)", guild_id)
        return {"applied": False, "error": "Testmodus: Discord-Update unterdrückt"}
    action = "reset" if (avatar_bytes is None) else "set"
    payload = {"guild_id": int(guild_id), "action": action}
    if avatar_bytes is not None:
        payload["image_b64"] = base64.b64encode(avatar_bytes).decode("ascii")
        det_mime = _detect_image_mime(avatar_bytes)
        if det_mime:
            payload["mime"] = det_mime
    # Gezieltes Diagnose-Logging vor dem POST (ohne Base64-Inhalte)
    try:
        img_len = len(payload.get("image_b64", "") or "")
    except Exception:
        img_len = 0
    logger.info(
        "IPC avatar send: keys=%s guild_id_type=%s action=%s image_b64_len=%s mime=%s",
        [k for k in payload.keys() if k != "image_b64"], type(payload.get("guild_id")).__name__, payload.get("action"),
        img_len, payload.get("mime"),
    )
    status, data = _ipc_request("/ipc/profile/avatar", payload, timeout=8.0)
    if status == 200 and isinstance(data, dict):
        # Rate-Limit sauber erkennen und freundliche Meldung liefern
        applied = bool(data.get("applied"))
        err_msg = data.get("error")
        if not applied and isinstance(err_msg, str):
            low = err_msg.lower()
            # Typischer Discord-Text: "you are changing your avatar too fast"
            if "avatar" in low and "too fast" in low:
                return {"applied": False,
                        "error": "Discord Rate Limit: Avatar-Änderung vorübergehend blockiert. Bitte später erneut anwenden."}
        return {"applied": applied, "error": err_msg}
    # Fehler detailliert auswerten und protokollieren
    code = data.get("code") if isinstance(data, dict) else None
    msg = data.get("error") if isinstance(data, dict) else None
    # Logging mit allen verfügbaren Details
    logger.warning(
        "IPC avatar apply failed: guild=%s status=%s code=%s error=%s",
        guild_id, status, code, msg,
    )
    # Konkrete Fehlerabbildung
    if status == 504 or code == "timeout":
        return {"applied": False, "error": "IPC timeout"}
    if status == 401 or code == "unauthorized":
        return {"applied": False, "error": "IPC unauthorized"}
    if status == 400:
        # Bei 400 kann es sich um Discord-Formfehler inkl. Rate-Limit handeln
        if isinstance(msg, str) and "too fast" in msg.lower() and "avatar" in (msg.lower()):
            return {"applied": False,
                    "error": "Discord Rate Limit: Avatar-Änderung vorübergehend blockiert. Bitte später erneut anwenden."}
        detail = msg or code or "invalid request"
        return {"applied": False, "error": f"Bad request: {detail}"}
    if status == 404:
        detail = msg or code or "not found"
        return {"applied": False, "error": f"Not found: {detail}"}
    if status == 503:
        detail = msg or code or "service unavailable"
        return {"applied": False, "error": f"Service unavailable: {detail}"}
    if status >= 500:
        detail = msg or code or "internal error"
        return {"applied": False, "error": f"IPC error {status}: {detail}"}
    # Fallback (auch 502/Netzfehler aus _ipc_request)
    return {"applied": False, "error": "IPC unavailable"}


async def _apply_guild_banner_async(guild_id: int, banner_bytes: bytes | None) -> dict:
    """Delegiert das Setzen/Zurücksetzen des Guild-Banners via IPC."""
    if _is_test_no_discord():
        logger.info("[TEST] Skip Discord banner update for guild %s (test mode active)", guild_id)
        return {"applied": False, "error": "Testmodus: Discord-Update unterdrückt"}
    action = "reset" if (banner_bytes is None) else "set"
    payload = {"guild_id": int(guild_id), "action": action}
    if banner_bytes is not None:
        payload["image_b64"] = base64.b64encode(banner_bytes).decode("ascii")
        det_mime = _detect_image_mime(banner_bytes)
        if det_mime:
            payload["mime"] = det_mime
    # Gezieltes Diagnose-Logging vor dem POST (ohne Base64-Inhalte)
    try:
        img_len = len(payload.get("image_b64", "") or "")
    except Exception:
        img_len = 0
    logger.info(
        "IPC banner send: keys=%s guild_id_type=%s action=%s image_b64_len=%s mime=%s",
        [k for k in payload.keys() if k != "image_b64"], type(payload.get("guild_id")).__name__, payload.get("action"),
        img_len, payload.get("mime"),
    )
    status, data = _ipc_request("/ipc/profile/banner", payload, timeout=8.0)
    if status == 200 and isinstance(data, dict):
        return {"applied": bool(data.get("applied")), "error": data.get("error")}
    # Fehler detailliert auswerten und protokollieren
    code = data.get("code") if isinstance(data, dict) else None
    msg = data.get("error") if isinstance(data, dict) else None
    logger.warning(
        "IPC banner apply failed: guild=%s status=%s code=%s error=%s",
        guild_id, status, code, msg,
    )
    if status == 504 or code == "timeout":
        return {"applied": False, "error": "IPC timeout"}
    if status == 401 or code == "unauthorized":
        return {"applied": False, "error": "IPC unauthorized"}
    if status == 400:
        detail = msg or code or "invalid request"
        return {"applied": False, "error": f"Bad request: {detail}"}
    if status == 404:
        detail = msg or code or "not found"
        return {"applied": False, "error": f"Not found: {detail}"}
    if status == 503:
        detail = msg or code or "service unavailable"
        return {"applied": False, "error": f"Service unavailable: {detail}"}
    if status >= 500:
        detail = msg or code or "internal error"
        return {"applied": False, "error": f"IPC error {status}: {detail}"}
    return {"applied": False, "error": "IPC unavailable"}


@api_bp.route("/personalization/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_personalization(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    if check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False) is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        data = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load personalization for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load personalization"), 500

    return jsonify(success=True, personalization={
        "nickname": data.get("nickname"),
        "avatar_path": data.get("avatar_path"),
        "banner_path": data.get("banner_path"),
    }), 200


@api_bp.route("/personalization/<int:guild_id>/image/<string:kind>", methods=["GET"])
@require_service_auth
def get_personalization_image(guild_id: int, kind: str):
    """Liefert die gespeicherten Personalisierungsbilder (avatar|banner) sicher aus.
    Erfordert user_id Query-Parameter und Guild-Berechtigung.
    """
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    # kind validieren
    if kind not in {"avatar", "banner"}:
        return jsonify(success=False, error="Invalid kind"), 400

    # AuthZ und Pool
    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    # Aktuelle Pfade laden
    try:
        data = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load personalization for image of guild %s", guild_id)
        return jsonify(success=False, error="Failed to load personalization"), 500

    rel_path = data.get(f"{kind}_path")
    if not rel_path or not isinstance(rel_path, str):
        return jsonify(success=False, error="Image not set"), 404

    # Pfad validieren: nur Dateien unterhalb api/data/personalization/<guild_id>/ zulassen.
    # Akzeptiere ggf. alte/abweichende gespeicherte Relativpfade mit optionalem Präfix "api/" oder führendem "./".
    base_dir = current_app.root_path
    norm_rel = rel_path.replace("\\", "/").lstrip("./")
    if norm_rel.startswith("api/"):
        norm_rel = norm_rel[4:]

    safe_prefix = f"data/personalization/{guild_id}/"
    if norm_rel.startswith("/") or ".." in norm_rel or not norm_rel.startswith(safe_prefix):
        logger.warning("Blocked suspicious image path for guild %s: %s", guild_id, rel_path)
        return jsonify(success=False, error="Invalid image path"), 400

    # Absoluten Pfad bilden und gegen das erlaubte Verzeichnis absichern
    abs_path = os.path.join(base_dir, norm_rel)
    try:
        real_abs = os.path.realpath(abs_path)
        allowed_dir = os.path.realpath(os.path.join(base_dir, "data", "personalization", str(guild_id)))
        if not real_abs.startswith(allowed_dir + os.sep) and real_abs != allowed_dir:
            logger.warning("Blocked image realpath outside allowed dir: guild=%s path=%s real=%s allowed=%s", guild_id,
                           rel_path, real_abs, allowed_dir)
            return jsonify(success=False, error="Invalid image path"), 400
    except Exception:
        return jsonify(success=False, error="Invalid image path"), 400

    if not os.path.isfile(real_abs):
        return jsonify(success=False, error="Image file not found"), 404

    # MIME bestimmen
    mime, _ = mimetypes.guess_type(real_abs)
    if not mime:
        # Fallback via Dateiendung
        ext = os.path.splitext(real_abs)[1].lower().lstrip(".")
        if ext == "jpg":
            ext = "jpeg"
        if ext in {"png", "jpeg", "gif", "webp"}:
            mime = f"image/{ext}"
        else:
            mime = "application/octet-stream"

    try:
        return send_file(real_abs, mimetype=mime, as_attachment=False, conditional=True)
    except Exception:
        logger.exception("Failed to send personalization image for guild %s", guild_id)
        return jsonify(success=False, error="Failed to send image"), 500


@api_bp.route("/personalization/<int:guild_id>/name", methods=["PUT"])
@require_service_auth
def put_personalization_name(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return jsonify(success=False, error="Invalid user_id format"), 400

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return jsonify(success=False, error="Server not found"), 404

    if check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False) is None:
        return jsonify(success=False, error="Forbidden: Insufficient permissions"), 403

    payload = request.get_json(silent=True) or {}
    nickname = payload.get("nickname")
    if nickname is not None and not isinstance(nickname, str):
        return jsonify(success=False, error="Invalid nickname type"), 400
    if nickname is not None:
        nickname = nickname.strip()
        if len(nickname) == 0:
            nickname = None
        elif len(nickname) > 32:
            return jsonify(success=False, error="Nickname too long (max 32)"), 400

    pool = api_db.get_pool()
    if pool is None:
        return jsonify(success=False, error="Service temporarily unavailable"), 503

    try:
        api_db.run_coro(svc_save_name(pool, guild_id, nickname), timeout=5.0)
    except Exception:
        logger.exception("Failed to save nickname for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save"), 500

    # Nickname via IPC im Bot-Prozess anwenden (Best-Effort)
    try:
        result = api_db.run_coro(_apply_guild_nickname_async(guild_id, nickname), timeout=7.0)
    except Exception:
        result = {"applied": False, "error": "IPC unavailable"}

    # Für Konsistenz zu Avatar-Upload auch discord_* Felder zurückgeben
    discord_applied = bool(result.get("applied", False))
    discord_error = result.get("error")

    return jsonify(success=True, applied=discord_applied, error=discord_error, discord_applied=discord_applied,
                   discord_error=discord_error), 200


def _require_guild_perm_and_pool(guild_id: int):
    raw_user_id = request.args.get("user_id")
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return None, None, (jsonify(success=False, error="Invalid user_id format"), 400)
    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return None, None, (jsonify(success=False, error="Server not found"), 404)
    if check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False) is None:
        return None, None, (jsonify(success=False, error="Forbidden: Insufficient permissions"), 403)
    pool = api_db.get_pool()
    if pool is None:
        return None, None, (jsonify(success=False, error="Service temporarily unavailable"), 503)
    return user_id, pool, None


@api_bp.route("/personalization/<int:guild_id>/avatar", methods=["POST"])
@require_service_auth
def post_personalization_avatar(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    if "file" not in request.files:
        return jsonify(success=False, error="No file"), 400
    file = request.files["file"]
    # Begrenztes Einlesen (Streaming) – Schutz vor großen Dateien
    try:
        stream = getattr(file, "stream", None) or file
        data_chunks = []
        total = 0
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                return jsonify(success=False, error="File too large"), 400
            data_chunks.append(chunk)
        data = b"".join(data_chunks)
    except Exception:
        return jsonify(success=False, error="Failed to read file"), 400

    base_dir = current_app.root_path
    try:
        abs_path, rel_path = safe_save_guild_image(base_dir, guild_id, "avatar", data)
    except ValueError as e:
        return jsonify(success=False, error=str(e)), 400
    except Exception:
        logger.exception("Avatar save failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save avatar"), 500

    # Alten Pfad laden, um Datei ggf. zu löschen
    try:
        current = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
        old_rel = current.get("avatar_path")
    except Exception:
        old_rel = None

    try:
        api_db.run_coro(svc_save_avatar(pool, guild_id, rel_path), timeout=5.0)
    except Exception:
        logger.exception("Failed to update avatar path for guild %s", guild_id)
        safe_delete_file(base_dir, rel_path)
        return jsonify(success=False, error="Failed to save avatar path"), 500

    # Alte Datei best-effort löschen
    if old_rel and old_rel != rel_path:
        safe_delete_file(base_dir, old_rel)

    # Nach erfolgreichem Upload/Speichern: automatisches Discord-Apply (best-effort)
    # Speicherung bleibt in jedem Fall erfolgreich; Discord-Fehler werden separat berichtet.
    discord_applied = False
    discord_error: str | None = None
    try:
        result = api_db.run_coro(_apply_guild_avatar_async(guild_id, data), timeout=9.0)
        if isinstance(result, dict):
            discord_applied = bool(result.get("applied"))
            discord_error = result.get("error")
    except Exception:
        # Netzwerk-/IPC-Fehler o.ä. nicht als Upload-Fehler behandeln
        discord_applied = False
        discord_error = "IPC unavailable"

    return (
        jsonify(
            success=True,
            avatar_path=rel_path,
            discord_applied=discord_applied,
            discord_error=discord_error,
        ),
        200,
    )


@api_bp.route("/personalization/<int:guild_id>/banner", methods=["POST"])
@require_service_auth
def post_personalization_banner(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    if "file" not in request.files:
        return jsonify(success=False, error="No file"), 400
    file = request.files["file"]
    # Begrenztes Einlesen (Streaming) – Schutz vor großen Dateien
    try:
        stream = getattr(file, "stream", None) or file
        data_chunks = []
        total = 0
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                return jsonify(success=False, error="File too large"), 400
            data_chunks.append(chunk)
        data = b"".join(data_chunks)
    except Exception:
        return jsonify(success=False, error="Failed to read file"), 400

    base_dir = current_app.root_path
    try:
        abs_path, rel_path = safe_save_guild_image(base_dir, guild_id, "banner", data)
    except ValueError as e:
        return jsonify(success=False, error=str(e)), 400
    except Exception:
        logger.exception("Banner save failed for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save banner"), 500

    # Alten Pfad laden und löschen
    try:
        current = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
        old_rel = current.get("banner_path")
    except Exception:
        old_rel = None

    try:
        api_db.run_coro(svc_save_banner(pool, guild_id, rel_path), timeout=5.0)
    except Exception:
        logger.exception("Failed to update banner path for guild %s", guild_id)
        safe_delete_file(base_dir, rel_path)
        return jsonify(success=False, error="Failed to save banner path"), 500

    if old_rel and old_rel != rel_path:
        safe_delete_file(base_dir, old_rel)

    # Nach erfolgreichem Upload/Speichern: automatisches Discord-Apply (best-effort)
    discord_applied = False
    discord_error: str | None = None
    try:
        result = api_db.run_coro(_apply_guild_banner_async(guild_id, data), timeout=9.0)
        if isinstance(result, dict):
            discord_applied = bool(result.get("applied"))
            discord_error = result.get("error")
    except Exception:
        discord_applied = False
        discord_error = "IPC unavailable"

    return jsonify(success=True, banner_path=rel_path, discord_applied=discord_applied,
                   discord_error=discord_error), 200


@api_bp.route("/personalization/<int:guild_id>/avatar", methods=["DELETE"])
@require_service_auth
def delete_personalization_avatar(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    base_dir = current_app.root_path
    try:
        current = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
        old_rel = current.get("avatar_path")
        api_db.run_coro(svc_save_avatar(pool, guild_id, None), timeout=5.0)
    except Exception:
        logger.exception("Failed to remove avatar for guild %s", guild_id)
        return jsonify(success=False, error="Failed to remove avatar"), 500
    safe_delete_file(base_dir, old_rel)
    # Best-effort: Avatar auf Discord zurücksetzen (avatar=None)
    discord_applied = False
    discord_error: str | None = None
    try:
        result = api_db.run_coro(_apply_guild_avatar_async(guild_id, None), timeout=8.0)
        if isinstance(result, dict):
            discord_applied = bool(result.get("applied"))
            discord_error = result.get("error")
    except Exception:
        discord_applied = False
        discord_error = "IPC unavailable"
    return jsonify(success=True, discord_applied=discord_applied, discord_error=discord_error), 200


@api_bp.route("/personalization/<int:guild_id>/banner", methods=["DELETE"])
@require_service_auth
def delete_personalization_banner(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    base_dir = current_app.root_path
    try:
        current = api_db.run_coro(svc_load_pers(pool, guild_id), timeout=5.0)
        old_rel = current.get("banner_path")
        api_db.run_coro(svc_save_banner(pool, guild_id, None), timeout=5.0)
    except Exception:
        logger.exception("Failed to remove banner for guild %s", guild_id)
        return jsonify(success=False, error="Failed to remove banner"), 500
    safe_delete_file(base_dir, old_rel)

    # Best-effort: Banner auf Discord entfernen (banner=None)
    discord_applied = False
    discord_error: str | None = None
    try:
        result = api_db.run_coro(_apply_guild_banner_async(guild_id, None), timeout=8.0)
        if isinstance(result, dict):
            discord_applied = bool(result.get("applied"))
            discord_error = result.get("error")
    except Exception:
        discord_applied = False
        discord_error = "IPC unavailable"

    return jsonify(success=True, discord_applied=discord_applied, discord_error=discord_error), 200


@api_bp.route("/personalization/<int:guild_id>/reset", methods=["POST"])
@require_service_auth
def post_personalization_reset(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    base_dir = current_app.root_path
    try:
        res = api_db.run_coro(svc_reset_pers(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to reset personalization for guild %s", guild_id)
        return jsonify(success=False, error="Failed to reset"), 500

    # Dateien bereinigen
    safe_delete_file(base_dir, res.get("old_avatar"))
    safe_delete_file(base_dir, res.get("old_banner"))

    # Discord-Reset (jeweils unabhängig): Nickname, Avatar, Banner
    reset_results = {"nickname": None, "avatar": None, "banner": None}
    try:
        reset_results["nickname"] = api_db.run_coro(_apply_guild_nickname_async(guild_id, None), timeout=6.0)
    except Exception:
        reset_results["nickname"] = {"applied": False, "error": "IPC unavailable"}
    try:
        reset_results["avatar"] = api_db.run_coro(_apply_guild_avatar_async(guild_id, None), timeout=8.0)
    except Exception:
        reset_results["avatar"] = {"applied": False, "error": "IPC unavailable"}
    try:
        reset_results["banner"] = api_db.run_coro(_apply_guild_banner_async(guild_id, None), timeout=8.0)
    except Exception:
        reset_results["banner"] = {"applied": False, "error": "IPC unavailable"}

    return jsonify(success=True, reset_results=reset_results), 200


# ---------------------------------------------
# Levelsystem: Status, Rank, Leaderboard, Config, Styles, Rollen
# ---------------------------------------------


async def _load_level_status_async(pool, guild_id: int) -> int:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT status FROM levelsystem WHERE guild_id=%s", (guild_id,))
            row = await cur.fetchone()
            return int(row[0]) if row else 0


async def _set_level_status_async(pool, guild_id: int, enabled: bool) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            val = 1 if enabled else 0
            await cur.execute(
                "INSERT INTO levelsystem (guild_id, status) VALUES (%s, %s) ON DUPLICATE KEY UPDATE status=VALUES(status)",
                (guild_id, val)
            )


async def _load_level_config_async(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # XP Boost / Multiplier
            await cur.execute("SELECT xp FROM levelxp WHERE guildID=%s", (guild_id,))
            r1 = await cur.fetchone()
            xp_multiplier = float(r1[0]) if r1 else 1.0
            xp_boost = bool(r1 is not None)
            # Channel Type
            await cur.execute("SELECT type FROM levelchannel WHERE guildID=%s", (guild_id,))
            r2 = await cur.fetchone()
            channel_type = r2[0] if r2 else "Last Channel"
            # Level Nachricht
            await cur.execute("SELECT message FROM levelmsg WHERE guildID=%s", (guild_id,))
            r3 = await cur.fetchone()
            level_message = r3[0] if r3 else None
            return {
                "xp_boost": xp_boost,
                "xp_multiplier": xp_multiplier,
                "channel_type": channel_type,
                "level_message": level_message,
            }


async def _save_level_config_async(pool, guild_id: int, cfg: dict) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            # xp_boost / xp_multiplier
            if "xp_boost" in cfg or "xp_multiplier" in cfg:
                xp_boost = bool(cfg.get("xp_boost", cfg.get("xp_boost_enabled", False)))
                xp_multiplier = float(cfg.get("xp_multiplier", 1.0))
                # Reset
                await cur.execute("DELETE FROM levelxp WHERE guildID=%s", (guild_id,))
                if xp_boost:
                    await cur.execute("INSERT INTO levelxp (guildID, xp) VALUES (%s, %s)", (guild_id, xp_multiplier))
            # channel_type
            if "channel_type" in cfg:
                await cur.execute("DELETE FROM levelchannel WHERE guildID=%s", (guild_id,))
                await cur.execute("INSERT INTO levelchannel (guildID, type) VALUES (%s, %s)",
                                  (guild_id, str(cfg.get("channel_type") or "Last Channel")))
            # level_message
            if "level_message" in cfg:
                await cur.execute("DELETE FROM levelmsg WHERE guildID=%s", (guild_id,))
                msg = cfg.get("level_message")
                if msg is not None and msg != "":
                    await cur.execute("INSERT INTO levelmsg (guildID, message) VALUES (%s, %s)", (guild_id, str(msg)))
    return await _load_level_config_async(pool, guild_id)


async def _add_level_role_async(pool, guild_id: int, role_id: int, level_req: int) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO levelroles (guildID, roleID, levelreq) VALUES (%s, %s, %s)",
                (guild_id, role_id, level_req)
            )


async def _delete_level_role_async(pool, guild_id: int, role_id: int | None = None,
                                   level_req: int | None = None) -> int:
    if role_id is None and level_req is None:
        return 0
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            if role_id is not None and level_req is not None:
                await cur.execute("DELETE FROM levelroles WHERE guildID=%s AND roleID=%s AND levelreq=%s",
                                  (guild_id, role_id, level_req))
            elif role_id is not None:
                await cur.execute("DELETE FROM levelroles WHERE guildID=%s AND roleID=%s", (guild_id, role_id))
            else:
                await cur.execute("DELETE FROM levelroles WHERE guildID=%s AND levelreq=%s", (guild_id, level_req))
            return cur.rowcount or 0  # type: ignore


async def _set_user_style_async(pool, guild_id: int, user_id: int, style: str) -> None:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO levelstyle (guild_id, client_id, style) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE style=VALUES(style)",
                (guild_id, user_id, style)
            )


def _require_guild_perm_and_pool(guild_id: int):
    """Hilfsfunktion: prüft user_id, Guild, Berechtigungen (manage_guild/Admin) und liefert DB‑Pool.

    Rückgabe: (user_id, pool, error_response|None)
    """
    if not is_bot_ready():
        return None, None, (jsonify(success=False, error="Service not ready"), 503)

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return None, None, (jsonify(success=False, error="Missing required parameter: user_id"), 400)
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return None, None, (jsonify(success=False, error="Invalid user_id format"), 400)

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return None, None, (jsonify(success=False, error="Server not found"), 404)

    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return None, None, (jsonify(success=False, error="Forbidden: Insufficient permissions"), 403)

    pool = api_db.get_pool()
    if pool is None:
        return None, None, (jsonify(success=False, error="Service temporarily unavailable"), 503)
    return user_id, pool, None


def _require_member_and_pool_basic(guild_id: int):
    """Wie _require_guild_perm_and_pool, aber ohne Manage‑Rechtepflicht (nur Mitgliedschaft)."""
    if not is_bot_ready():
        return None, None, (jsonify(success=False, error="Service not ready"), 503)

    raw_user_id = request.args.get("user_id") or request.headers.get("X-User-ID")
    if not raw_user_id:
        return None, None, (jsonify(success=False, error="Missing required parameter: user_id"), 400)
    user_id = validate_user_id(raw_user_id)
    if user_id is None:
        return None, None, (jsonify(success=False, error="Invalid user_id format"), 400)

    cache = get_guild_cache()
    guild = cache.get(guild_id)
    if not guild:
        return None, None, (jsonify(success=False, error="Server not found"), 404)

    # Nur Mitgliedschaft prüfen (kein Manage‑Zwang)
    perm_info = check_user_guild_permissions(None, guild, user_id, allow_api_fetch=False)
    if perm_info is None:
        return None, None, (jsonify(success=False, error="Forbidden: Insufficient permissions"), 403)

    pool = api_db.get_pool()
    if pool is None:
        return None, None, (jsonify(success=False, error="Service temporarily unavailable"), 503)
    return user_id, pool, None


@api_bp.route("/guilds/<int:guild_id>/levels/status", methods=["PUT"])
@require_service_auth
def put_levels_status(guild_id: int):
    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", False))
    try:
        api_db.run_coro(_set_level_status_async(pool, guild_id, enabled), timeout=5.0)
    except Exception:
        logger.exception("Failed to update levels status for guild %s", guild_id)
        return jsonify(success=False, error="Failed to update status"), 500
    return jsonify(success=True, enabled=enabled), 200


@api_bp.route("/guilds/<int:guild_id>/levels/status", methods=["GET"])
@require_service_auth
def get_levels_status(guild_id: int):
    """Liefert den aktuellen Levelsystem-Status. Wenn kein Eintrag existiert,
    werden Standardwerte (disabled/0) gestreamt.
    """
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_val = api_db.run_coro(_load_level_status_async(pool, guild_id), timeout=5.0)
        enabled = bool(int(status_val or 0))
    except Exception:
        logger.exception("Failed to load levels status for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load status"), 500
    return jsonify(success=True, enabled=enabled, status=int(enabled)), 200


@api_bp.route("/guilds/<int:guild_id>/levels/config", methods=["PUT"])
@require_service_auth
def put_levels_config(guild_id: int):
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        cfg = api_db.run_coro(_save_level_config_async(pool, guild_id, payload), timeout=8.0)
    except Exception:
        logger.exception("Failed to update level config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to update config"), 500
    return jsonify(success=True, config=cfg), 200


@api_bp.route("/guilds/<int:guild_id>/levels/config", methods=["GET"])
@require_service_auth
def get_levels_config(guild_id: int):
    """Liefert die aktuelle Level-Konfiguration. Fehlen Werte in der DB,
    werden sinnvolle Standardwerte (xp_boost=false, xp_multiplier=1.0,
    channel_type="Last Channel", level_message=None) zurückgegeben.
    """
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        cfg = api_db.run_coro(_load_level_config_async(pool, guild_id), timeout=6.0)
    except Exception:
        logger.exception("Failed to load level config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load config"), 500
    return jsonify(success=True, config=cfg), 200


@api_bp.route("/guilds/<int:guild_id>/levels/style/<int:user_id>", methods=["PUT"])
@require_service_auth
def put_user_style(guild_id: int, user_id: int):
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    style = (payload.get("style") or "").strip()
    if not style:
        return jsonify(success=False, error="style required"), 400
    try:
        api_db.run_coro(_set_user_style_async(pool, guild_id, user_id, style), timeout=6.0)
    except Exception:
        logger.exception("Failed to set user style for guild %s user %s", guild_id, user_id)
        return jsonify(success=False, error="Failed to set style"), 500
    return jsonify(success=True, style=style), 200


@api_bp.route("/guilds/<int:guild_id>/levels/roles", methods=["POST"])
@require_service_auth
def post_level_role(guild_id: int):
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    role_id = validate_user_id(payload.get("role_id"))
    try:
        level = int(payload.get("level"))
    except Exception:
        level = None
    if not role_id or level is None or level < 0:
        return jsonify(success=False, error="Invalid input"), 400
    try:
        api_db.run_coro(_add_level_role_async(pool, guild_id, role_id, level), timeout=6.0)
    except Exception:
        logger.exception("Failed to add level role for guild %s", guild_id)
        return jsonify(success=False, error="Failed to add role"), 500
    return jsonify(success=True), 200


@api_bp.route("/guilds/<int:guild_id>/levels/roles", methods=["DELETE"])
@require_service_auth
def delete_level_role(guild_id: int):
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    role_id = payload.get("role_id")
    level = payload.get("level")
    rid = validate_user_id(role_id) if role_id is not None else None
    try:
        lvl = int(level) if level is not None else None
    except Exception:
        lvl = None
    if rid is None and lvl is None:
        return jsonify(success=False, error="Must provide role_id or level"), 400
    try:
        deleted = api_db.run_coro(_delete_level_role_async(pool, guild_id, rid, lvl), timeout=6.0)
    except Exception:
        logger.exception("Failed to delete level role for guild %s", guild_id)
        return jsonify(success=False, error="Failed to delete role"), 500
    return jsonify(success=True, deleted=int(deleted)), 200


# =============================
#   Welcome & Leave
# =============================


@api_bp.route("/messages/<int:guild_id>/welcome", methods=["GET"])
@require_service_auth
def get_welcome_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        cfg = api_db.run_coro(svc_load_welcome(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load welcome config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load"), 500
    return jsonify(success=True, data=cfg), 200


@api_bp.route("/messages/<int:guild_id>/welcome", methods=["PUT", "PATCH"])
@require_service_auth
def put_welcome_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
    except Exception:
        return jsonify(success=False, error="Invalid channel_id"), 400
    message = payload.get("message")
    mode = (payload.get("mode") or "").lower()
    if mode not in ("banner", "embed"):
        return jsonify(success=False, error="Invalid mode; must be 'banner' or 'embed'"), 400
    try:
        api_db.run_coro(svc_save_welcome(pool, guild_id, channel_id=channel_id, message=message, mode=mode),
                        timeout=6.0)
    except ValueError as e:
        return jsonify(success=False, error=str(e)), 400
    except Exception:
        logger.exception("Failed to save welcome config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save"), 500
    return jsonify(success=True), 200


@api_bp.route("/messages/<int:guild_id>/welcome", methods=["DELETE"])
@require_service_auth
def delete_welcome_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        api_db.run_coro(svc_delete_welcome(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to delete welcome config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to delete"), 500
    return jsonify(success=True), 200


@api_bp.route("/messages/<int:guild_id>/welcome/test", methods=["POST"])
@require_service_auth
def post_welcome_test(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id")) if payload.get("channel_id") is not None else None
    except Exception:
        return jsonify(success=False, error="Invalid channel_id"), 400
    message = payload.get("message")
    mode = (payload.get("mode") or "").lower() if payload.get("mode") is not None else None

    # Fallback auf gespeicherte Konfiguration
    try:
        cfg = api_db.run_coro(svc_load_welcome(pool, guild_id), timeout=5.0)
    except Exception:
        cfg = {"enabled": False}
    if channel_id is None:
        channel_id = cfg.get("channel_id")
    if mode is None:
        mode = (cfg.get("mode") or "embed")
    if not channel_id:
        return jsonify(success=False, error="No channel configured"), 400

    # Preview senden (best‑effort, ohne Platzhalter‑Expansion)
    async def _send_preview():
        bot = get_bot_instance()
        guild = bot.get_guild(guild_id) if bot else None
        if not guild:
            return False, "Guild not available"
        ch = guild.get_channel(channel_id)
        if not ch:
            return False, "Channel not found"
        try:
            if mode == "embed":
                emb = discord.Embed(title="👋 Willkommen (Vorschau)", description=(message or ""))
                await ch.send(embed=emb)
            else:
                # Banner‑Modus: einfache Textvorschau, da Bildgenerierung Cog‑intern ist
                await ch.send(content=(message or "Willkommens‑Banner Vorschau"))
            return True, None
        except Exception as e:
            return False, str(e)

    try:
        ok, err_txt = submit_bot_task(_send_preview(), timeout=8.0)
    except Exception as e:
        ok, err_txt = False, str(e)
    return jsonify(success=bool(ok), error=err_txt), (200 if ok else 500)


@api_bp.route("/messages/<int:guild_id>/leave", methods=["GET"])
@require_service_auth
def get_leave_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        cfg = api_db.run_coro(svc_load_leave(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to load leave config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load"), 500
    return jsonify(success=True, data=cfg), 200


@api_bp.route("/messages/<int:guild_id>/leave", methods=["PUT", "PATCH"])
@require_service_auth
def put_leave_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
    except Exception:
        return jsonify(success=False, error="Invalid channel_id"), 400
    message = payload.get("message")
    try:
        api_db.run_coro(svc_save_leave(pool, guild_id, channel_id=channel_id, message=message), timeout=6.0)
    except Exception:
        logger.exception("Failed to save leave config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to save"), 500
    return jsonify(success=True), 200


@api_bp.route("/messages/<int:guild_id>/leave", methods=["DELETE"])
@require_service_auth
def delete_leave_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        api_db.run_coro(svc_delete_leave(pool, guild_id), timeout=5.0)
    except Exception:
        logger.exception("Failed to delete leave config for guild %s", guild_id)
        return jsonify(success=False, error="Failed to delete"), 500
    return jsonify(success=True), 200


@api_bp.route("/messages/<int:guild_id>/leave/test", methods=["POST"])
@require_service_auth
def post_leave_test(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id")) if payload.get("channel_id") is not None else None
    except Exception:
        return jsonify(success=False, error="Invalid channel_id"), 400
    message = payload.get("message")

    # Fallback auf gespeicherte Konfiguration
    try:
        cfg = api_db.run_coro(svc_load_leave(pool, guild_id), timeout=5.0)
    except Exception:
        cfg = {"enabled": False}
    if channel_id is None:
        channel_id = cfg.get("channel_id")
    if not channel_id:
        return jsonify(success=False, error="No channel configured"), 400

    async def _send_preview():
        bot = get_bot_instance()
        guild = bot.get_guild(guild_id) if bot else None
        if not guild:
            return False, "Guild not available"
        ch = guild.get_channel(channel_id)
        if not ch:
            return False, "Channel not found"
        try:
            emb = discord.Embed(title="👋 Abschied (Vorschau)", description=(message or ""))
            await ch.send(embed=emb)
            return True, None
        except Exception as e:
            return False, str(e)

    try:
        ok, err_txt = submit_bot_task(_send_preview(), timeout=8.0)
    except Exception as e:
        ok, err_txt = False, str(e)
    return jsonify(success=bool(ok), error=err_txt), (200 if ok else 500)


# =============================
#           Giveaways
# =============================


@api_bp.route("/giveaways/<int:guild_id>/active", methods=["GET"])
@require_service_auth
def list_giveaways_active(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/giveaways/list", {"guild_id": guild_id, "include_ended": False})
    except Exception:
        logger.exception("IPC list giveaways failed (active) for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>/ended", methods=["GET"])
@require_service_auth
def list_giveaways_ended(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/giveaways/list", {"guild_id": guild_id, "include_ended": True})
    except Exception:
        logger.exception("IPC list giveaways failed (ended) for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>", methods=["POST"])
@require_service_auth
def create_giveaway(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    user_id, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
        prize = (payload.get("prize") or "").strip()
        winners = int(payload.get("winners") or 1)
        duration_seconds = int(payload.get("duration_seconds") or 0)
        raw_ends_at = payload.get("ends_at")
        ends_at = _parse_unix_timestamp(raw_ends_at) if raw_ends_at is not None else 0
        role_name = (payload.get("role_name") or None)
        level = payload.get("level")
        level = int(level) if level is not None else None
        messages_required = payload.get("messages_required")
        messages_required = int(messages_required) if messages_required is not None else None
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if not channel_id or not prize:
        return jsonify(success=False, error="channel_id and prize required"), 400
    req = {
        "guild_id": guild_id,
        "creator_id": int(user_id),
        "channel_id": channel_id,
        "prize": prize,
        "winners": winners,
        "duration_seconds": duration_seconds,
        "ends_at": ends_at,
        "role_name": role_name,
        "level": level,
        "messages_required": messages_required,
    }
    try:
        status_code, data = _ipc_request("/ipc/giveaways/create", req, timeout=10.0)
    except Exception:
        logger.exception("IPC create giveaway failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>/<int:message_id>/end", methods=["POST"])
@require_service_auth
def end_giveaway(guild_id: int, message_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/giveaways/end", {"guild_id": guild_id, "message_id": message_id})
    except Exception:
        logger.exception("IPC end giveaway failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>/<int:message_id>/cancel", methods=["POST"])
@require_service_auth
def cancel_giveaway(guild_id: int, message_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/giveaways/cancel", {"guild_id": guild_id, "message_id": message_id})
    except Exception:
        logger.exception("IPC cancel giveaway failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>/<int:message_id>/reroll", methods=["POST"])
@require_service_auth
def reroll_giveaway(guild_id: int, message_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/giveaways/reroll", {"guild_id": guild_id, "message_id": message_id})
    except Exception:
        logger.exception("IPC reroll giveaway failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/giveaways/<int:guild_id>/<int:message_id>", methods=["GET"])
@require_service_auth
def get_giveaway_detail(guild_id: int, message_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        async def _fetch(pool, gid, mid):
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT guildID, channelID, messageID, prize, winners, time, ended FROM giveaway_active WHERE messageID=%s AND guildID=%s",
                        (mid, gid),
                    )
                    row = await cur.fetchone()
                    if not row:
                        return None, 0
                    await cur.execute("SELECT COUNT(*) FROM giveaway_entrys WHERE messageID=%s", (mid,))
                    cnt = (await cur.fetchone())[0]
                    return row, cnt

        row, cnt = api_db.run_coro(_fetch(pool, guild_id, message_id), timeout=6.0)
        if not row:
            return jsonify(success=False, error="Not found"), 404
        data = {
            "id": str(row[2]),
            "guild_id": str(row[0]),
            "channel_id": str(row[1]),
            "message_id": str(row[2]),
            "prize": row[3],
            "winners": int(row[4]),
            "winner_count": int(row[4]),
            "ends_at": int(row[5]),
            "ended": bool(int(row[6])),
            "entries": int(cnt),
            "participant_count": int(cnt),
        }
        return jsonify(success=True, giveaway=data), 200
    except Exception:
        logger.exception("Failed to fetch giveaway detail for guild %s", guild_id)
        return jsonify(success=False, error="Failed to load"), 500


# =============================
#             Backups
# =============================


@api_bp.route("/backups/<int:guild_id>", methods=["GET"])
@require_service_auth
def list_backups(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/backups/list", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC list backups failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/backups/<int:guild_id>/<code>", methods=["GET"])
@require_service_auth
def get_backup_detail(guild_id: int, code: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/backups/detail", {"guild_id": guild_id, "code": code})
    except Exception:
        logger.exception("IPC backup detail failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    # Bei Erfolg: Antwort anreichern (Export-Links, Includes-Liste, Dateinamen, Mimetypes)
    if status_code == 200 and isinstance(data, dict) and data.get("success") and isinstance(data.get("data"), dict):
        d = dict(data["data"])  # flache Kopie
        includes_raw = (d.get("includes") or "").strip()
        includes_list = [p.strip() for p in includes_raw.split(",") if p.strip()] if includes_raw else []

        # Erwartete Dateinamen wie im Export: astra-backup_<code>_v<version>.<ext>
        code_val = d.get("code") or code
        version_val = int(d.get("version") or 0)
        filenames = {
            "zst": f"astra-backup_{code_val}_v{version_val}.zst.json",
            "gz": f"astra-backup_{code_val}_v{version_val}.gz.json",
            "json": f"astra-backup_{code_val}_v{version_val}.json",
        }
        mimetypes = {
            "zst": "application/zstd",
            "gz": "application/gzip",
            "json": "application/json",
        }
        base = request.url_root.rstrip("/")
        export_urls = {
            fmt: f"{base}/backups/{guild_id}/{code_val}/export?fmt={fmt}"
            for fmt in ("zst", "gz", "json")
        }

        d["includes_list"] = includes_list
        d["export"] = {
            "urls": export_urls,
            "filenames": filenames,
            "mimetypes": mimetypes,
            "available_formats": ["zst", "gz", "json"],
        }

        # Optional: kompletten Payload (Rollen/Channels/Overwrites) mitliefern, wenn ?full=1|true gesetzt
        full_q = str(request.args.get("full", "")).lower()
        if full_q in {"1", "true", "yes", "on"}:
            try:
                st2, ex = _ipc_request(
                    "/ipc/backups/export",
                    {"guild_id": guild_id, "code": code_val, "fmt": "json"},
                    timeout=30.0,
                )
                if st2 == 200 and isinstance(ex, dict) and ex.get("success") and isinstance(ex.get("data_b64"), str):
                    raw = base64.b64decode(ex["data_b64"], validate=True)
                    # JSON-Inhalt in Objekt wandeln; es ist ein reiner JSON-Dump
                    try:
                        payload_obj = json.loads(raw.decode("utf-8"))
                    except Exception:
                        # Falls BOM/Encoding-Kantenfälle o. ä.
                        payload_obj = json.loads(raw.decode("utf-8", errors="replace"))
                    d["payload"] = payload_obj
                else:
                    # IPC-Fehler sauber durchreichen als Hinweisfeld
                    d["payload_error"] = {"status": st2, "data": ex}
            except Exception:
                logger.exception("IPC backup export (inline full) failed for guild %s", guild_id)
                d["payload_error"] = {"status": 503, "error": "IPC unavailable"}
        data["data"] = d
    return jsonify(data), status_code


@api_bp.route("/backups/<int:guild_id>", methods=["POST"])
@require_service_auth
def post_backup_create(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/backups/create", {"guild_id": guild_id}, timeout=20.0)
    except Exception:
        logger.exception("IPC backup create failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/backups/<int:guild_id>/<code>", methods=["DELETE"])
@require_service_auth
def delete_backup(guild_id: int, code: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/backups/delete", {"guild_id": guild_id, "code": code})
    except Exception:
        logger.exception("IPC backup delete failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/backups/<int:guild_id>/<code>/restore", methods=["POST"])
@require_service_auth
def post_backup_restore(guild_id: int, code: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    confirm = bool(payload.get("confirm", False))
    if not confirm:
        return jsonify(success=False, error="Confirmation required"), 400
    try:
        status_code, data = _ipc_request("/ipc/backups/restore", {"guild_id": guild_id, "code": code}, timeout=10.0)
    except Exception:
        logger.exception("IPC backup restore failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/backups/<int:guild_id>/status", methods=["GET"])
@require_service_auth
def get_backup_status(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/backups/status", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC backup status failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


# Neu: Backup-Export (Datei)
@api_bp.route("/backups/<int:guild_id>/<code>/export", methods=["GET"])
@require_service_auth
def get_backup_export(guild_id: int, code: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    fmt = (request.args.get("fmt") or "zst").strip().lower()
    try:
        status_code, data = _ipc_request(
            "/ipc/backups/export",
            {"guild_id": guild_id, "code": code, "fmt": fmt},
            timeout=30.0,
        )
    except Exception:
        logger.exception("IPC backup export failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503

    if status_code != 200 or not isinstance(data, dict) or not data.get("success"):
        # Fehler unverändert durchreichen
        return jsonify(data), status_code

    try:
        raw = base64.b64decode(data.get("data_b64") or "", validate=True)
    except Exception:
        return jsonify(success=False, error="Invalid data from IPC"), 502

    filename = data.get("filename") or f"{code}.{fmt}.json"
    # Mimetype heuristisch bestimmen
    mime = "application/octet-stream"
    fn_lower = filename.lower()
    if fn_lower.endswith(".zst.json"):
        mime = "application/zstd"
    elif fn_lower.endswith(".gz.json"):
        mime = "application/gzip"
    elif fn_lower.endswith(".json"):
        mime = "application/json"

    return send_file(BytesIO(raw), as_attachment=True, download_name=filename, mimetype=mime)


# Neu: Backup-Import (Datei hochladen)
@api_bp.route("/backups/<int:guild_id>/import", methods=["POST"])
@require_service_auth
def post_backup_import(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    overwrite = False
    # overwrite aus Form, Query oder JSON erlauben
    if request.form and "overwrite" in request.form:
        overwrite = str(request.form.get("overwrite")).lower() in {"1", "true", "yes", "on"}
    elif request.args and "overwrite" in request.args:
        overwrite = str(request.args.get("overwrite")).lower() in {"1", "true", "yes", "on"}
    else:
        payload = request.get_json(silent=True) or {}
        if "overwrite" in payload:
            overwrite = bool(payload.get("overwrite"))

    # Datei einlesen (multipart bevorzugt, ansonsten Raw-Body)
    file_bytes: bytes | None = None
    if hasattr(request, "files") and "file" in request.files:
        fs = request.files["file"]
        try:
            file_bytes = fs.read()
        except Exception:
            return jsonify(success=False, error="Failed to read uploaded file"), 400
    else:
        try:
            raw = request.get_data(cache=False)
            file_bytes = raw if raw else None
        except Exception:
            file_bytes = None

    if not file_bytes or len(file_bytes) == 0:
        return jsonify(success=False, error="No file provided"), 400

    try:
        b64 = base64.b64encode(file_bytes).decode("ascii")
        status_code, data = _ipc_request(
            "/ipc/backups/import",
            {"guild_id": guild_id, "overwrite": bool(overwrite), "file_b64": b64},
            timeout=30.0,
        )
    except Exception:
        logger.exception("IPC backup import failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503

    return jsonify(data), status_code


# =============================
#     YouTube & Twitch Notifier
# =============================


@api_bp.route("/notifier/<int:guild_id>/subscriptions", methods=["GET"])
@require_service_auth
def get_notifier_subscriptions(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status_code, data = _ipc_request("/ipc/notifier/list", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC notifier list failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/notifier/<int:guild_id>/subscriptions", methods=["POST"])
@require_service_auth
def post_notifier_subscribe(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        platform = str(payload.get("platform") or "").lower()
        channel_id = int(payload.get("channel_id"))
        content_id = (payload.get("content_id") or "").strip()
        ping_role_id = payload.get("ping_role_id")
        ping_role_id = int(ping_role_id) if ping_role_id is not None else None
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if platform not in {"youtube", "twitch"} or not content_id:
        return jsonify(success=False, error="Invalid platform or content_id"), 400
    try:
        status_code, data = _ipc_request(
            "/ipc/notifier/subscribe",
            {"guild_id": guild_id, "platform": platform, "channel_id": channel_id, "content_id": content_id,
             "ping_role_id": ping_role_id},
        )
    except Exception:
        logger.exception("IPC notifier subscribe failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/notifier/<int:guild_id>/subscriptions", methods=["PATCH"])
@require_service_auth
def patch_notifier_subscription(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, error="Invalid payload"), 400

    try:
        platform = str(payload.get("platform") or "").strip().lower()
        old_channel_id = int(payload.get("old_channel_id"))
        old_content_id = str(payload.get("old_content_id") or "").strip()
        channel_id = int(payload.get("channel_id"))
        content_id = str(payload.get("content_id") or "").strip()
        ping_role_raw = payload.get("ping_role_id")
        if isinstance(payload.get("old_channel_id"), bool) or isinstance(payload.get("channel_id"), bool):
            raise ValueError
        if isinstance(ping_role_raw, bool):
            raise ValueError
        ping_role_id = int(ping_role_raw) if ping_role_raw is not None else None
    except (TypeError, ValueError):
        return jsonify(success=False, error="Invalid payload"), 400

    if (
            platform not in {"youtube", "twitch"}
            or old_channel_id <= 0 or channel_id <= 0
            or not old_content_id or not content_id
            or len(old_content_id) > 255 or len(content_id) > 255
            or (ping_role_id is not None and ping_role_id <= 0)
    ):
        return jsonify(success=False, error="Invalid payload"), 400

    try:
        status_code, data = _ipc_request(
            "/ipc/notifier/update",
            {
                "guild_id": guild_id,
                "platform": platform,
                "old_channel_id": old_channel_id,
                "old_content_id": old_content_id,
                "channel_id": channel_id,
                "content_id": content_id,
                "ping_role_id": ping_role_id,
            },
        )
    except Exception:
        logger.exception("IPC notifier update failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/notifier/<int:guild_id>/subscriptions", methods=["DELETE"])
@require_service_auth
def delete_notifier_subscription(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        platform = str(payload.get("platform") or "").lower()
        channel_id = int(payload.get("channel_id"))
        content_id = (payload.get("content_id") or "").strip()
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if platform not in {"youtube", "twitch"} or not content_id:
        return jsonify(success=False, error="Invalid platform or content_id"), 400
    try:
        status_code, data = _ipc_request(
            "/ipc/notifier/unsubscribe",
            {"guild_id": guild_id, "platform": platform, "channel_id": channel_id, "content_id": content_id},
        )
    except Exception:
        logger.exception("IPC notifier unsubscribe failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route(
    "/notifier/<int:guild_id>/subscriptions/enabled",
    methods=["POST"],
)
@require_service_auth
def post_notifier_subscription_enable(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify(success=False, error="Invalid payload"), 400

    platform = payload.get("platform")
    content_id = payload.get("content_id")
    enabled = payload.get("enabled")
    channel_id_raw = payload.get("channel_id")

    if (
            not isinstance(platform, str)
            or not isinstance(content_id, str)
            or not isinstance(enabled, bool)
            or isinstance(channel_id_raw, bool)
    ):
        return jsonify(success=False, error="Invalid payload"), 400

    try:
        channel_id = int(channel_id_raw)
    except (TypeError, ValueError):
        return jsonify(success=False, error="Invalid channel_id"), 400

    platform = platform.strip().lower()
    content_id = content_id.strip()

    if (
            channel_id <= 0
            or platform not in {"youtube", "twitch"}
            or not content_id
            or len(content_id) > 255
    ):
        return jsonify(success=False, error="Invalid payload"), 400

    status_code, data = _ipc_request(
        "/ipc/notifier/subscription_enable",
        {
            "guild_id": guild_id,
            "platform": platform,
            "channel_id": channel_id,
            "content_id": content_id,
            "enabled": enabled,
        },
    )

    return jsonify(data), status_code


@api_bp.route(
    "/notifier/<int:guild_id>/platform/<string:platform>/enabled",
    methods=["POST"],
)
@require_service_auth
def post_notifier_enable(guild_id: int, platform: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503

    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err

    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify(success=False, error="Invalid payload"), 400

    enabled = payload.get("enabled")

    if not isinstance(enabled, bool):
        return jsonify(success=False, error="enabled must be boolean"), 400

    platform = platform.strip().lower()

    if platform not in {"youtube", "twitch"}:
        return jsonify(success=False, error="Invalid platform"), 400

    status_code, data = _ipc_request(
        "/ipc/notifier/enable",
        {
            "guild_id": guild_id,
            "platform": platform,
            "enabled": enabled,
        },
    )

    return jsonify(data), status_code


@api_bp.route("/notifier/<int:guild_id>/platform/<string:platform>/enabled", methods=["GET"])
@require_service_auth
def get_notifier_enabled(guild_id: int, platform: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    platform = platform.lower()
    if platform not in {"youtube", "twitch"}:
        return jsonify(success=False, error="Invalid platform"), 400
    try:
        status_code, data = _ipc_request(
            "/ipc/notifier/enabled_get",
            {"guild_id": guild_id, "platform": platform},
        )
    except Exception:
        logger.exception("IPC notifier enabled_get failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


@api_bp.route("/notifier/<int:guild_id>/platform/<string:platform>/resolve", methods=["GET"])
@require_service_auth
def get_notifier_resolve(guild_id: int, platform: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    platform = platform.lower()
    if platform not in {"youtube", "twitch"}:
        return jsonify(success=False, error="Invalid platform"), 400
    content_id = (request.args.get("content_id") or "").strip()
    if not content_id:
        return jsonify(success=False, error="content_id required"), 400
    try:
        status_code, data = _ipc_request(
            "/ipc/notifier/resolve",
            {"guild_id": guild_id, "platform": platform, "content_id": content_id},
        )
    except Exception:
        logger.exception("IPC notifier resolve failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    return jsonify(data), status_code


# =============================
#        Temporary Voice
# =============================


@api_bp.route("/tempvoice/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_tempvoice_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/tempvoice/get", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC tempvoice get failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "get_failed")), 500


@api_bp.route("/tempvoice/<int:guild_id>", methods=["POST"])
@require_service_auth
def post_tempvoice_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        visibility = (payload.get("visibility") or "").strip().lower()
        role_id = payload.get("role_id")
        role_id = int(role_id) if role_id is not None else None
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if visibility not in {"jeder", "rolle", "privat"}:
        return jsonify(success=False, error="Invalid visibility"), 400
    if visibility == "rolle" and role_id is None:
        return jsonify(success=False, error="role_id required for visibility=rolle"), 400
    try:
        status, data = _ipc_request("/ipc/tempvoice/set",
                                    {"guild_id": guild_id, "visibility": visibility, "role_id": role_id}, timeout=12.0)
    except Exception:
        logger.exception("IPC tempvoice set failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") in {"guild_not_found", "channel_not_found"}):
        return jsonify(success=False, error="Server or channel not found"), 404
    if status == 400:
        return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "invalid_payload")), 400
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "set_failed")), 500


@api_bp.route("/tempvoice/<int:guild_id>", methods=["DELETE"])
@require_service_auth
def delete_tempvoice_config(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/tempvoice/disable", {"guild_id": guild_id}, timeout=12.0)
    except Exception:
        logger.exception("IPC tempvoice disable failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "disable_failed")), 500


# =============================
#           AutoReact
# =============================


@api_bp.route("/autoreact/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_autoreact_rules(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/autoreact/list", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC autoreact list failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "list_failed")), 500


@api_bp.route("/autoreact/<int:guild_id>", methods=["POST"])
@require_service_auth
def post_autoreact_rule(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
        emoji = (payload.get("emoji") or "").strip()
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if not emoji:
        return jsonify(success=False, error="emoji required"), 400
    try:
        status, data = _ipc_request("/ipc/autoreact/set",
                                    {"guild_id": guild_id, "channel_id": channel_id, "emoji": emoji})
    except Exception:
        logger.exception("IPC autoreact set failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict) and data.get("success"):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") in {"guild_not_found", "channel_not_found"}):
        return jsonify(success=False, error="Server or channel not found"), 404
    if status == 400:
        return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "invalid_payload")), 400
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "set_failed")), 500


@api_bp.route("/autoreact/<int:guild_id>", methods=["DELETE"])
@require_service_auth
def delete_autoreact_rule(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    try:
        status, data = _ipc_request("/ipc/autoreact/delete", {"guild_id": guild_id, "channel_id": channel_id})
    except Exception:
        logger.exception("IPC autoreact delete failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "delete_failed")), 500


# =============================
#       Community Goals
# =============================


@api_bp.route("/goals/<int:guild_id>", methods=["GET"])
@require_service_auth
def list_goals(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    include_finished = request.args.get("include_finished", "true").lower() in {"1", "true", "yes", "on"}
    try:
        status, data = _ipc_request("/ipc/goals/list", {"guild_id": guild_id, "include_finished": include_finished})
    except Exception:
        logger.exception("IPC goals list failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "list_failed")), 500


@api_bp.route("/goals/<int:guild_id>/status", methods=["GET"])
@require_service_auth
def get_goals_status(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/goals/status", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC goals status failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "status_failed")), 500


@api_bp.route("/goals/<int:guild_id>", methods=["POST"])
@require_service_auth
def create_goal(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
        ends_at = _parse_unix_timestamp(payload.get("ends_at"))
        reward_role_id = payload.get("reward_role_id")
        reward_role_id = int(reward_role_id) if reward_role_id is not None else None
        reward_text = (payload.get("reward_text") or None)
        conditions = payload.get("conditions") or []
        if not isinstance(conditions, list):
            raise ValueError()
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if not ends_at or not channel_id or not conditions:
        return jsonify(success=False, error="channel_id, ends_at and conditions required"), 400
    try:
        status, data = _ipc_request(
            "/ipc/goals/create",
            {
                "guild_id": guild_id,
                "channel_id": channel_id,
                "ends_at": ends_at,
                "reward_role_id": reward_role_id,
                "reward_text": reward_text,
                "conditions": conditions,
                "created_by": request.args.get("user_id"),
            },
            timeout=15.0,
        )
    except Exception:
        logger.exception("IPC goals create failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (400, 404):
        return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "bad_request")), status
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "create_failed")), 500


@api_bp.route("/goals/<int:guild_id>/<int:goal_id>", methods=["PATCH"])
@require_service_auth
def update_goal(guild_id: int, goal_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
        ends_at = _parse_unix_timestamp(payload.get("ends_at"))
        reward_role_id = int(payload["reward_role_id"]) if payload.get("reward_role_id") else None
        reward_text = str(payload.get("reward_text") or "").strip() or None
        conditions = payload.get("conditions") or []
        if not channel_id or not ends_at or not isinstance(conditions, list) or not conditions:
            raise ValueError()
        allowed = {"messages", "voice_minutes", "xp", "levelups", "new_users", "ban_free", "commands_used"}
        seen = set()
        normalized = []
        for condition in conditions:
            typ = str(condition.get("type") or "").strip()
            target = int(condition.get("target"))
            if typ not in allowed or target <= 0 or typ in seen:
                raise ValueError()
            seen.add(typ)
            normalized.append({"type": typ, "target": target})
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    try:
        status, data = _ipc_request("/ipc/goals/update", {
            "guild_id": guild_id, "goal_id": goal_id, "channel_id": channel_id,
            "ends_at": ends_at, "reward_role_id": reward_role_id,
            "reward_text": reward_text, "conditions": normalized,
        }, timeout=20.0)
    except Exception:
        logger.exception("IPC goals update failed for guild %s goal %s", guild_id, goal_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (400, 404, 409):
        return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "bad_request")), status
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "update_failed")), 500


@api_bp.route("/goals/<int:guild_id>/<int:goal_id>/finish", methods=["POST"])
@require_service_auth
def finish_goal(guild_id: int, goal_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/goals/finish", {"guild_id": guild_id, "goal_id": goal_id}, timeout=15.0)
    except Exception:
        logger.exception("IPC goals finish failed for guild %s goal %s", guild_id, goal_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404:
        return jsonify(success=False, error="Not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "finish_failed")), status if status < 500 else 500


@api_bp.route("/goals/<int:guild_id>/<int:goal_id>", methods=["DELETE"])
@require_service_auth
def delete_goal(guild_id: int, goal_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/goals/delete", {"guild_id": guild_id, "goal_id": goal_id}, timeout=10.0)
    except Exception:
        logger.exception("IPC goals delete failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404:
        return jsonify(success=False, error="Not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "delete_failed")), 500


@api_bp.route("/goals/<int:guild_id>/<int:goal_id>/active", methods=["POST"])
@require_service_auth
def post_goal_active(guild_id: int, goal_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    active = bool(payload.get("active", True))
    try:
        status, data = _ipc_request("/ipc/goals/activate", {"guild_id": guild_id, "goal_id": goal_id, "active": active})
    except Exception:
        logger.exception("IPC goals activate failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404:
        return jsonify(success=False, error="Not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "activate_failed")), 500


# =============================
#            Counting
# =============================


@api_bp.route("/counting/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_counting(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/counting/get", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC counting get failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "get_failed")), 500


@api_bp.route("/counting/<int:guild_id>", methods=["POST"])
@require_service_auth
def post_counting(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        channel_id = int(payload.get("channel_id"))
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    try:
        status, data = _ipc_request("/ipc/counting/set", {"guild_id": guild_id, "channel_id": channel_id})
    except Exception:
        logger.exception("IPC counting set failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") in {"guild_not_found", "channel_not_found"}):
        return jsonify(success=False, error="Server or channel not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "set_failed")), 500


@api_bp.route("/counting/<int:guild_id>", methods=["DELETE"])
@require_service_auth
def delete_counting(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/counting/disable", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC counting disable failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "disable_failed")), 500


# =============================
#              Tags
# =============================


@api_bp.route("/tags/<int:guild_id>", methods=["GET"])
@require_service_auth
def list_tags(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/tags/list", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC tags list failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404 or (isinstance(data, dict) and data.get("code") == "guild_not_found"):
        return jsonify(success=False, error="Server not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "list_failed")), 500


@api_bp.route("/tags/<int:guild_id>/<string:name>", methods=["GET"])
@require_service_auth
def get_tag(guild_id: int, name: str):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/tags/get", {"guild_id": guild_id, "name": name})
    except Exception:
        logger.exception("IPC tags get failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404:
        return jsonify(success=False, error="Not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "get_failed")), 500


@api_bp.route("/tags/<int:guild_id>", methods=["POST"])
@require_service_auth
def post_tag(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    try:
        name = (payload.get("name") or "").strip()
        content = (payload.get("content") or "").strip()
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    if not name or not content:
        return jsonify(success=False, error="name and content required"), 400
    try:
        status, data = _ipc_request("/ipc/tags/set", {"guild_id": guild_id, "name": name, "content": content})
    except Exception:
        logger.exception("IPC tags set failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "set_failed")), 500


@api_bp.route("/tags/<int:guild_id>", methods=["DELETE"])
@require_service_auth
def delete_tag(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify(success=False, error="name required"), 400
    try:
        status, data = _ipc_request("/ipc/tags/delete", {"guild_id": guild_id, "name": name})
    except Exception:
        logger.exception("IPC tags delete failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status == 404:
        return jsonify(success=False, error="Not found"), 404
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "delete_failed")), 500


# =============================
#            Birthday
# =============================


@api_bp.route("/birthday/<int:guild_id>", methods=["GET"])
@require_service_auth
def get_birthday(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    try:
        status, data = _ipc_request("/ipc/birthday/get", {"guild_id": guild_id})
    except Exception:
        logger.exception("IPC birthday get failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "get_failed")), 500


@api_bp.route("/birthday/<int:guild_id>", methods=["PUT"])
@require_service_auth
def put_birthday(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    # Alle Felder optional: channel_id, message_template, send_hour, send_minute, tz_name, use_embed
    try:
        req = {"guild_id": guild_id}
        if payload.get("channel_id") is not None:
            req["channel_id"] = int(payload.get("channel_id"))
        if payload.get("message_template") is not None:
            req["message_template"] = str(payload.get("message_template"))
        if payload.get("send_hour") is not None:
            req["send_hour"] = int(payload.get("send_hour"))
        if payload.get("send_minute") is not None:
            req["send_minute"] = int(payload.get("send_minute"))
        if payload.get("tz_name") is not None:
            req["tz_name"] = str(payload.get("tz_name"))
        if payload.get("use_embed") is not None:
            req["use_embed"] = bool(payload.get("use_embed"))
    except Exception:
        return jsonify(success=False, error="Invalid payload"), 400
    try:
        status, data = _ipc_request("/ipc/birthday/set", req)
    except Exception:
        logger.exception("IPC birthday set failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "set_failed")), 500


@api_bp.route("/birthday/<int:guild_id>/enabled", methods=["POST"])
@require_service_auth
def post_birthday_enabled(guild_id: int):
    if not is_bot_ready():
        return jsonify(success=False, error="Service not ready"), 503
    _, pool, err = _require_guild_perm_and_pool(guild_id)
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", True))
    try:
        status, data = _ipc_request("/ipc/birthday/enabled", {"guild_id": guild_id, "enabled": enabled})
    except Exception:
        logger.exception("IPC birthday enabled failed for guild %s", guild_id)
        return jsonify(success=False, error="IPC unavailable"), 503
    if status == 200 and isinstance(data, dict):
        return jsonify(data), 200
    if status in (401, 502, 503, 504):
        return jsonify(success=False, error="Service not ready"), 503
    return jsonify(success=False, error=(data.get("code") if isinstance(data, dict) else "enable_failed")), 500
