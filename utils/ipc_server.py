"""
Lightweight local IPC server for Bot actions (publish/update/move ticket panels).

Constraints:
- Binds only to 127.0.0.1
- Requires shared secret via header 'X-Astra-IPC-Key'
- Runs inside the Discord bot event loop (aiohttp.web)

This module intentionally has no imports from the API process.
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlparse
import os
import json
import logging
import os
from typing import Any, Optional
import discord
import base64
from typing import Tuple
import time
from aiohttp import web
import hmac

logger = logging.getLogger("astra.ipc")


class BotIPC:
    def __init__(self, bot, *, host: str = "127.0.0.1", port: int = 8765, secret: Optional[str] = None):
        self.bot = bot
        self.host = host
        self.port = port
        self.secret = secret or os.environ.get("ASTRA_IPC_KEY") or ""
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    def _auth(self, request: web.Request) -> bool:
        """Konstante-Zeit-Authentifizierung über Service-Key.

        - Verwendet hmac.compare_digest für Timing-Schutz.
        - Leere Secrets werden abgelehnt.
        """
        key = request.headers.get("X-Astra-IPC-Key") or ""
        secret = self.secret or ""
        if not secret:
            # Ohne Secret niemals autorisieren
            return False
        try:
            return hmac.compare_digest(key, secret)
        except Exception:
            return False

    async def _json(self, request: web.Request) -> dict:
        try:
            return await request.json()
        except Exception as e:
            # Gezielte Laufzeitdiagnose: Parsingfehler inkl. Typ & Message loggen (ohne Payloadinhalte)
            try:
                ctype = getattr(request, "content_type", None)
            except Exception:
                ctype = None
            logger.warning(
                "IPC JSON parse failed: content_type=%s err_type=%s err=%s",
                ctype,
                type(e).__name__,
                str(e),
            )
            return {}

    async def _handle_publish(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            from cogs.ticket import api_publish_ticket_panel  # local import to avoid hard coupling
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            category_id = int(data.get("category_id")) if data.get("category_id") is not None else 0
            role_id = int(data.get("role_id")) if data.get("role_id") is not None else 0
            title = (data.get("title") or "").strip()
            description = (data.get("description") or "").strip()
            if not guild_id or not channel_id or not title:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            res = await api_publish_ticket_panel(
                self.bot,
                guild_id=guild_id,
                channel_id=channel_id,
                category_id=category_id,
                role_id=role_id,
                title=title,
                description=description,
            )
            return web.json_response({"success": True, "status": "published", **{k: str(v) for k, v in res.items()}}, status=200)
        except asyncio.TimeoutError:
            return web.json_response({"success": False, "code": "timeout"}, status=504)
        except PermissionError:
            return web.json_response({"success": False, "code": "permission_denied"}, status=403)
        except Exception:
            logger.exception("IPC publish failed")
            return web.json_response({"success": False, "code": "publish_failed"}, status=500)

    async def _handle_update(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            from cogs.ticket import api_update_ticket_panel
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            message_id = int(data.get("message_id"))
            title = (data.get("title") or None)
            description = (data.get("description") or None)
            if not guild_id or not channel_id or not message_id:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            await api_update_ticket_panel(
                self.bot,
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                title=title,
                description=description,
            )
            return web.json_response({"success": True, "status": "updated"}, status=200)
        except asyncio.TimeoutError:
            return web.json_response({"success": False, "code": "timeout"}, status=504)
        except FileNotFoundError:
            return web.json_response({"success": False, "code": "message_not_found"}, status=410)
        except Exception:
            logger.exception("IPC update failed")
            return web.json_response({"success": False, "code": "update_failed"}, status=500)

    async def _handle_rr_create(self, request: web.Request) -> web.Response:
        """Erstellt ein Reaction-Role-Panel: sendet die Discord-Nachricht und gibt message_id zurück.
        Erwartetes Payload:
        {
          guild_id, channel_id, style ("buttons"|"select"),
          embed_title, embed_description, embed_color (hex ohne # oder int als string),
          embed_image, embed_thumbnail,
          entries: [{role_id, label, emoji}]
        }
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            style = str(data.get("style") or "").strip().lower()
            embed_title = (data.get("embed_title") or "").strip()
            embed_description = (data.get("embed_description") or None)
            embed_color_raw = data.get("embed_color")
            embed_image = (data.get("embed_image") or None)
            embed_thumbnail = (data.get("embed_thumbnail") or None)
            entries = data.get("entries") or []
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        if not guild_id or not channel_id or style not in {"buttons", "select"} or not embed_title or not isinstance(entries, list) or not entries:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
        try:
            channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
        except Exception:
            channel = None
        if channel is None or getattr(channel, "guild", None) is None or channel.guild.id != guild_id:
            return web.json_response({"success": False, "code": "invalid_channel"}, status=400)

        # Rollen/Entries prüfen und vorbereiten
        role_payload = []
        for e in entries:
            if not isinstance(e, dict):
                return web.json_response({"success": False, "code": "invalid_entry"}, status=400)
            try:
                rid = int(e.get("role_id"))
            except Exception:
                return web.json_response({"success": False, "code": "invalid_role_id"}, status=400)
            label = (e.get("label") or "").strip()
            emoji = (e.get("emoji") or None)
            if not rid or not label:
                return web.json_response({"success": False, "code": "invalid_entry"}, status=400)
            role = guild.get_role(rid)
            if role is None:
                return web.json_response({"success": False, "code": "role_not_found"}, status=400)
            try:
                if role.is_default():
                    return web.json_response({"success": False, "code": "invalid_role"}, status=400)
            except Exception:
                if getattr(role, "name", "@everyone") == "@everyone":
                    return web.json_response({"success": False, "code": "invalid_role"}, status=400)

            # Hierarchie-Check
            if getattr(guild, "me", None) and getattr(guild.me, "top_role", None):
                try:
                    if role >= guild.me.top_role:
                        return web.json_response({"success": False, "code": "role_not_manageable"}, status=403)
                except Exception:
                    return web.json_response({"success": False, "code": "role_not_manageable"}, status=403)

            role_payload.append({"role_id": rid, "label": label, "emoji": emoji})

        # Embed erzeugen
        color_val = None
        try:
            if isinstance(embed_color_raw, str) and embed_color_raw.strip():
                s = embed_color_raw.strip().lower().lstrip("#")
                color_val = int(s, 16)
            elif isinstance(embed_color_raw, int):
                color_val = int(embed_color_raw)
        except Exception:
            color_val = None

        # URL-Validierung: nur http/https mit Host erlauben
        def _is_http_url(val) -> bool:
            try:
                s = str(val).strip()
                if not s:
                    return False
                p = urlparse(s)
                return p.scheme in {"http", "https"} and bool(p.netloc)
            except Exception:
                return False

        def _norm_url(val):
            s = str(val).strip() if val is not None else ""
            return s if _is_http_url(s) else None

        embed_kw = {}
        if color_val is not None:
            embed_kw["color"] = color_val
        embed = discord.Embed(title=embed_title, description=embed_description or discord.Embed.Empty, **embed_kw)
        # Thumbnail separat prüfen
        thumb_url = _norm_url(embed_thumbnail)
        if thumb_url:
            try:
                embed.set_thumbnail(url=thumb_url)
            except Exception:
                logger.warning("RR create: failed to set thumbnail url after validation: %r", thumb_url)
        elif embed_thumbnail:
            # ungültiger Wert wurde geliefert
            try:
                prev = str(embed_thumbnail)
            except Exception:
                prev = "<unrepr>"
            logger.warning("RR create: skip invalid thumbnail URL: %s", prev[:200])

        # Image separat prüfen
        image_url = _norm_url(embed_image)
        if image_url:
            try:
                embed.set_image(url=image_url)
            except Exception:
                logger.warning("RR create: failed to set image url after validation: %r", image_url)
        elif embed_image:
            try:
                prev = str(embed_image)
            except Exception:
                prev = "<unrepr>"
            logger.warning("RR create: skip invalid image URL: %s", prev[:200])

        # View erzeugen und Nachricht senden
        try:
            from cogs.reactionrole import ReactionRole
            rr_cog = self.bot.get_cog("ReactionRole")
            if rr_cog is None:
                raise RuntimeError("ReactionRole cog not available")
            view = await rr_cog.setup_persistent_view(role_payload, style) if asyncio.iscoroutinefunction(rr_cog.setup_persistent_view) else rr_cog.setup_persistent_view(role_payload, style)
            msg = await channel.send(embed=embed, view=view)
            try:
                self.bot.add_view(view, message_id=msg.id)
            except Exception:
                pass
            return web.json_response({"success": True, "message_id": str(msg.id), "channel_id": str(channel_id)}, status=200)
        except asyncio.TimeoutError:
            return web.json_response({"success": False, "code": "timeout"}, status=504)
        except PermissionError:
            return web.json_response({"success": False, "code": "permission_denied"}, status=403)
        except Exception:
            logger.exception("IPC rr create failed")
            return web.json_response({"success": False, "code": "publish_failed"}, status=500)

    async def _handle_move(self, request: web.Request) -> web.Response:
        """
        Sicheres Verschieben eines Panels:
        1) Neue Nachricht im Zielkanal posten
        2) Neue Message-ID/Config speichern
        3) Alte Nachricht löschen
        Bei Fehlern: Alter Zustand bleibt erhalten.
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            from cogs.ticket import api_publish_ticket_panel
            guild_id = int(data.get("guild_id"))
            old_channel_id = int(data.get("old_channel_id"))
            old_message_id = int(data.get("old_message_id"))
            new_channel_id = int(data.get("new_channel_id"))
            category_id = int(data.get("category_id")) if data.get("category_id") is not None else 0
            role_id = int(data.get("role_id")) if data.get("role_id") is not None else 0
            title = (data.get("title") or "").strip()
            description = (data.get("description") or "").strip()
            if not all([guild_id, old_channel_id, old_message_id, new_channel_id]) or not title:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            # 1) Neue Nachricht posten
            res = await api_publish_ticket_panel(
                self.bot,
                guild_id=guild_id,
                channel_id=new_channel_id,
                category_id=category_id,
                role_id=role_id,
                title=title,
                description=description,
            )
            new_message_id = int(res.get("message_id"))

            # 2) Alte Nachricht sicher löschen (wenn vorhanden)
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                raise RuntimeError("Guild not available")
            old_ch = guild.get_channel(old_channel_id) or await guild.fetch_channel(old_channel_id)
            try:
                if hasattr(old_ch, "get_partial_message"):
                    await old_ch.get_partial_message(old_message_id).delete()
                else:
                    msg = await old_ch.fetch_message(old_message_id)
                    await msg.delete()
            except Exception:
                # Nicht kritisch: Teilfehler melden
                return web.json_response({
                    "success": True,
                    "status": "moved_old_delete_failed",
                    "channel_id": str(new_channel_id),
                    "message_id": str(new_message_id),
                }, status=200)

            return web.json_response({
                "success": True,
                "status": "moved",
                "channel_id": str(new_channel_id),
                "message_id": str(new_message_id),
            }, status=200)
        except PermissionError:
            return web.json_response({"success": False, "code": "permission_denied"}, status=403)
        except asyncio.TimeoutError:
            return web.json_response({"success": False, "code": "timeout"}, status=504)
        except Exception:
            logger.exception("IPC move failed")
            return web.json_response({"success": False, "code": "move_failed"}, status=500)

    async def _handle_delete(self, request: web.Request) -> web.Response:
        """
        Löscht eine veröffentlichte Panel-Nachricht in Discord.
        Anforderungen:
        - 404 (Not Found) ist zulässig und wird als success zurückgegeben ("message_missing").
        - Bei fehlenden Berechtigungen 403 zurückgeben, damit der Aufrufer die DB nicht löscht.
        - Keine DB-Änderungen hier – nur Discord-Operationen.
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            message_id = int(data.get("message_id"))
            if not guild_id or not channel_id or not message_id:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return web.json_response({"success": False, "code": "guild_unavailable"}, status=503)

            ch = guild.get_channel(channel_id)
            if ch is None:
                try:
                    ch = await guild.fetch_channel(channel_id)
                except discord.NotFound:  # type: ignore
                    # Kanal selbst existiert nicht mehr -> Nachricht ist zwangsläufig weg
                    return web.json_response({"success": True, "status": "message_missing"}, status=200)
                except discord.Forbidden:  # type: ignore
                    return web.json_response({"success": False, "code": "permission_denied"}, status=403)
                except Exception:
                    logger.exception("IPC delete: fetch_channel failed")
                    return web.json_response({"success": False, "code": "delete_failed"}, status=500)

            # Berechtigungen prüfen
            try:
                me = guild.me or await guild.fetch_member(self.bot.user.id)  # type: ignore
            except Exception:
                logger.exception("IPC delete: fetch_member(self) failed")
                me = None
            perms = ch.permissions_for(me) if (me is not None and hasattr(ch, "permissions_for")) else None
            if not perms or not getattr(perms, "manage_messages", False):
                # Fallback: Manche Bots können auch ohne manage_messages eigene Nachrichten löschen,
                # aber wenn Permissions klar fehlen, geben wir 403 zurück.
                # Löschversuch erfolgt dennoch – wenn erfolgreich, prima; wenn nicht, 403.
                try:
                    # Teilschnittstelle verwenden, wenn verfügbar
                    if hasattr(ch, "get_partial_message"):
                        await ch.get_partial_message(message_id).delete()
                    else:
                        msg = await ch.fetch_message(message_id)
                        await msg.delete()
                except discord.Forbidden:  # type: ignore
                    return web.json_response({"success": False, "code": "permission_denied"}, status=403)
                except discord.NotFound:  # type: ignore
                    return web.json_response({"success": True, "status": "message_missing"}, status=200)
                except Exception:
                    logger.exception("IPC delete failed (no perms branch)")
                    return web.json_response({"success": False, "code": "delete_failed"}, status=500)
                return web.json_response({"success": True, "status": "deleted"}, status=200)

            # Regulärer Löschpfad
            try:
                if hasattr(ch, "get_partial_message"):
                    await ch.get_partial_message(message_id).delete()
                else:
                    msg = await ch.fetch_message(message_id)
                    await msg.delete()
                return web.json_response({"success": True, "status": "deleted"}, status=200)
            except discord.NotFound:  # type: ignore
                return web.json_response({"success": True, "status": "message_missing"}, status=200)
            except discord.Forbidden:  # type: ignore
                return web.json_response({"success": False, "code": "permission_denied"}, status=403)
            except Exception:
                logger.exception("IPC delete failed")
                return web.json_response({"success": False, "code": "delete_failed"}, status=500)
        except asyncio.TimeoutError:
            return web.json_response({"success": False, "code": "timeout"}, status=504)
        except Exception:
            logger.exception("IPC delete handler error")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    async def _handle_delete_complete(self, request: web.Request) -> web.Response:
        """
        Zentraler IPC-Handler für die vollständige Löschung eines Panels via panel_key.
        Ruft die zentrale Bot-Funktion 'delete_panel_completely' auf.
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            from cogs.ticket import delete_panel_completely
            guild_id = int(data.get("guild_id"))
            panel_key = data.get("panel_key")
            if not guild_id or not panel_key:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            
            res = await delete_panel_completely(self.bot, guild_id, panel_key)
            return web.json_response({"success": True, **res}, status=200)
        except RuntimeError as e:
            return web.json_response({"success": False, "code": str(e)}, status=404 if "not found" in str(e).lower() else 500)
        except Exception:
            logger.exception("IPC complete delete failed")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    async def start(self):
        # Erhöhe gezielt das Upload-Limit für eingehende Requests, damit
        # base64-kodierte Bilddaten (Avatar/Banner) trotz JSON-Overhead
        # akzeptiert werden. Bildvalidierung bleibt weiterhin bei 8 MiB.
        # 12 MiB = 12 * 1024 * 1024 Bytes
        app = web.Application(client_max_size=12 * 1024 * 1024)
        app.add_routes([
            web.post("/ipc/panel/publish", self._handle_publish),
            web.post("/ipc/panel/update", self._handle_update),
            web.post("/ipc/panel/move", self._handle_move),
            web.post("/ipc/panel/delete", self._handle_delete),
            web.post("/ipc/panel/delete_complete", self._handle_delete_complete),
            # Reaction-Role Endpunkte
            web.post("/ipc/reactionroles/create", self._handle_rr_create),
            # Ressourcen-Endpunkte für Dashboard-Dropdowns
            web.post("/ipc/resources/roles", self._handle_roles),
            web.post("/ipc/resources/channels", self._handle_channels),
            web.post("/ipc/resources/categories", self._handle_categories),
            web.post("/ipc/resources/members/lookup", self._handle_members_lookup),
            web.post("/ipc/resources/emojis", self._handle_emojis),
            # Benutzerprofil-Auflösung (global, nicht guild-gebunden)
            web.post("/ipc/discord/user_profile", self._handle_user_profile),
            # Neue Profil-Endpunkte (Guild-spezifisch für den Bot)
            web.post("/ipc/profile/nickname", self._handle_profile_nickname),
            web.post("/ipc/profile/avatar", self._handle_profile_avatar),
            web.post("/ipc/profile/banner", self._handle_profile_banner),
            # Giveaways (IPC)
            web.post("/ipc/giveaways/create", self._handle_gw_create2),
            web.post("/ipc/giveaways/end", self._handle_gw_end2),
            web.post("/ipc/giveaways/cancel", self._handle_gw_cancel2),
            web.post("/ipc/giveaways/reroll", self._handle_gw_reroll2),
            web.post("/ipc/giveaways/list", self._handle_gw_list2),
            # Backups (IPC)
            web.post("/ipc/backups/create", self._handle_backup_create2),
            web.post("/ipc/backups/list", self._handle_backup_list2),
            web.post("/ipc/backups/detail", self._handle_backup_detail2),
            web.post("/ipc/backups/delete", self._handle_backup_delete2),
            web.post("/ipc/backups/restore", self._handle_backup_restore2),
            web.post("/ipc/backups/status", self._handle_backup_status2),
            web.post("/ipc/backups/export", self._handle_backup_export2),
            web.post("/ipc/backups/import", self._handle_backup_import2),
            # Notifier (YouTube/Twitch)
            web.post("/ipc/notifier/subscribe", self._handle_notifier_subscribe),
            web.post("/ipc/notifier/update", self._handle_notifier_update),
            web.post("/ipc/notifier/unsubscribe", self._handle_notifier_unsubscribe),
            web.post("/ipc/notifier/subscription_enable", self._handle_notifier_subscription_enable),
            web.post("/ipc/notifier/list", self._handle_notifier_list),
            web.post("/ipc/notifier/enable", self._handle_notifier_enable),
            web.post("/ipc/notifier/enabled_get", self._handle_notifier_enabled_get),
            web.post("/ipc/notifier/resolve", self._handle_notifier_resolve),
            # Temporary Voice (JoinHub / Tempchannels)
            web.post("/ipc/tempvoice/get", self._handle_tempvoice_get2),
            web.post("/ipc/tempvoice/set", self._handle_tempvoice_set2),
            web.post("/ipc/tempvoice/disable", self._handle_tempvoice_disable2),
            # AutoReact
            web.post("/ipc/autoreact/list", self._handle_autoreact_list2),
            web.post("/ipc/autoreact/set", self._handle_autoreact_set2),
            web.post("/ipc/autoreact/delete", self._handle_autoreact_delete2),
            # Community Goals
            web.post("/ipc/goals/list", self._handle_goals_list2),
            web.post("/ipc/goals/status", self._handle_goals_status2),
            web.post("/ipc/goals/create", self._handle_goals_create2),
            web.post("/ipc/goals/update", self._handle_goals_update2),
            web.post("/ipc/goals/finish", self._handle_goals_finish2),
            web.post("/ipc/goals/delete", self._handle_goals_delete2),
            web.post("/ipc/goals/activate", self._handle_goals_activate2),
            # Counting
            web.post("/ipc/counting/get", self._handle_counting_get2),
            web.post("/ipc/counting/set", self._handle_counting_set2),
            web.post("/ipc/counting/disable", self._handle_counting_disable2),
            # Tags / Custom Commands
            web.post("/ipc/tags/list", self._handle_tags_list2),
            web.post("/ipc/tags/get", self._handle_tags_get2),
            web.post("/ipc/tags/set", self._handle_tags_set2),
            web.post("/ipc/tags/delete", self._handle_tags_delete2),
            # Birthday (server settings)
            web.post("/ipc/birthday/get", self._handle_birthday_get2),
            web.post("/ipc/birthday/set", self._handle_birthday_set2),
            web.post("/ipc/birthday/enabled", self._handle_birthday_enabled2),
        ])
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self.host, port=self.port)
        await self._site.start()
        logger.info("Bot IPC started on %s:%s", self.host, self.port)

    async def stop(self):
        if self._site:
            await self._site.stop()
        if self._runner:
            await self._runner.cleanup()

    # =============================
    #    Ressourcen: Rollen/Chans
    # =============================

    async def _handle_roles(self, request: web.Request) -> web.Response:
        """Liefert Rollen einer Guild (ohne @everyone)."""
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            if guild_id_raw is None:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            guild_id = int(guild_id_raw)
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            out = []
            for r in g.roles:
                # @everyone nicht anzeigen
                if r.name == "@everyone":
                    continue
                color_val = 0
                try:
                    color_val = int(getattr(r.color, "value", 0))
                except Exception:
                    color_val = 0
                out.append({
                    "id": str(r.id),
                    "name": r.name,
                    "color": color_val,
                })
            return web.json_response({"success": True, "roles": out}, status=200)
        except Exception:
            logger.exception("IPC roles handler error")
            return web.json_response({"success": False, "code": "roles_failed"}, status=500)

    async def _handle_channels(self, request: web.Request) -> web.Response:
        """Liefert Kanäle einer Guild (alle Typen außer Kategorien; parent_id und Typ enthalten)."""
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            if guild_id_raw is None:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            guild_id = int(guild_id_raw)
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            out = []
            # g.channels enthält bereits alle Chans; Kategorien separieren wir, daher skip bei CategoryChannel
            # Sortierung nach Position für konsistente Ausgabe
            channels = sorted(g.channels, key=lambda c: getattr(c, "position", 0))
            for ch in channels:
                try:
                    # Kategorien hier auslassen, diese liefert eigener Endpoint
                    if isinstance(ch, discord.CategoryChannel):
                        continue
                except Exception:
                    # Falls Typprüfung fehlschlägt, weiter – UI kann "type" auswerten
                    pass
                parent_id = getattr(ch, "category_id", None)
                # Falls category_id nicht direkt da ist, evtl. über .category
                if parent_id is None and hasattr(ch, "category") and ch.category:
                    parent_id = ch.category.id

                ch_type = getattr(ch, "type", None)
                ch_type_val = int(getattr(ch_type, "value", 0)) if ch_type is not None else 0
                out.append({
                    "id": str(getattr(ch, "id", 0)),
                    "name": getattr(ch, "name", str(getattr(ch, "id", "unknown"))),
                    "type": ch_type_val,
                    "position": int(getattr(ch, "position", 0)),
                    "parent_id": str(parent_id) if parent_id else None,
                })
            return web.json_response({"success": True, "channels": out}, status=200)
        except Exception:
            logger.exception("IPC channels handler error")
            return web.json_response({"success": False, "code": "channels_failed"}, status=500)

    # =============================
    #        Temporary Voice v2
    # =============================

    async def _tv_resolve_visibility2(self, joinhub: discord.VoiceChannel | None) -> str | None:
        if not joinhub:
            return None
        try:
            ovw = joinhub.overwrites
            everyone = joinhub.guild.default_role
            o = ovw.get(everyone)
            if o is None:
                return None
            if bool(o.view_channel) and bool(o.connect):
                return "jeder"
            if o.view_channel is False and o.connect is False:
                for role, rov in ovw.items():
                    if isinstance(role, discord.Role) and role != everyone:
                        if bool(rov.view_channel) and bool(rov.connect):
                            return "rolle"
                return "privat"
            return None
        except Exception:
            return None

    async def _handle_tempvoice_get2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            joinhub_id = None
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channel_id FROM tempchannels WHERE guild_id=%s", (guild_id,))
                    row = await cur.fetchone()
                    if row:
                        joinhub_id = int(row[0])
            joinhub = g.get_channel(joinhub_id) if joinhub_id else None
            category_id = joinhub.category_id if isinstance(joinhub, discord.VoiceChannel) and joinhub.category_id else None
            visibility = await self._tv_resolve_visibility2(joinhub) if isinstance(joinhub, discord.VoiceChannel) else None
            return web.json_response({
                "success": True,
                "data": {
                    "enabled": bool(joinhub_id and joinhub),
                    "hub_channel_id": str(joinhub.id) if isinstance(joinhub, discord.VoiceChannel) else None,
                    "category_id": str(category_id) if category_id else None,
                    "visibility": visibility,
                }
            }, status=200)
        except Exception:
            logger.exception("IPC tempvoice get failed (v2)")
            return web.json_response({"success": False, "code": "get_failed"}, status=500)

    async def _handle_tempvoice_set2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            visibility = (data.get("visibility") or "").strip().lower()
            role_id = data.get("role_id")
            role_id = int(role_id) if role_id is not None else None
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        if visibility not in ("jeder", "rolle", "privat"):
            return web.json_response({"success": False, "code": "invalid_visibility"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            if visibility == "jeder":
                ovw = {
                    g.default_role: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, use_voice_activation=True),
                    g.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, use_voice_activation=True, manage_channels=True),
                }
            elif visibility == "privat":
                ovw = {
                    g.default_role: discord.PermissionOverwrite(view_channel=False, connect=False, use_voice_activation=True),
                    g.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, use_voice_activation=True, manage_channels=True),
                }
            else:
                if role_id is None:
                    return web.json_response({"success": False, "code": "role_required"}, status=400)
                base_role = g.get_role(role_id)
                if base_role is None:
                    return web.json_response({"success": False, "code": "role_not_found"}, status=404)
                ovw = {
                    g.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
                    g.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True),
                }
                for r in g.roles:
                    try:
                        if r.position >= base_role.position:
                            ovw[r] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
                    except Exception:
                        continue
                for key, current in list(ovw.items()):
                    ovw[key] = discord.PermissionOverwrite(
                        view_channel=current.view_channel,
                        connect=current.connect,
                        speak=current.speak,
                        use_voice_activation=True
                    )

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channel_id FROM tempchannels WHERE guild_id=%s", (guild_id,))
                    row = await cur.fetchone()
                    async def create_setup():
                        category = await g.create_category("Private Sprachkanäle", overwrites=ovw, reason="Voicesetup")
                        joinhub = await g.create_voice_channel("Join to create", category=category, overwrites=ovw, reason="Voicesetup")
                        interface = await g.create_text_channel("interface", category=category, overwrites=ovw, reason="Voicesetup")
                        try:
                            from cogs.tempchannel import TempChannelView
                            embed = discord.Embed(title="Interface", description="> Stelle deinen Tempchannel mit den Buttons unten ein.", colour=discord.Colour.blue())
                            if g.icon:
                                embed.set_footer(icon_url=g.icon.url, text="Du kannst deinen Tempchannel mit den Buttons einstellen.")
                            await interface.send(embed=embed, view=TempChannelView())
                        except Exception:
                            pass
                        return category, joinhub
                    if row is None:
                        category, joinhub = await create_setup()
                        await cur.execute("INSERT INTO tempchannels (guild_id, channel_id) VALUES (%s,%s)", (guild_id, joinhub.id))
                        await conn.commit()
                        return web.json_response({"success": True, "created": True, "hub_channel_id": str(joinhub.id), "category_id": str(category.id)}, status=200)
                    joinhub_id = int(row[0])
                    joinhub = g.get_channel(joinhub_id)
                    category = joinhub.category if isinstance(joinhub, discord.VoiceChannel) else None
                    if not joinhub or not category:
                        category, joinhub = await create_setup()
                        await cur.execute("UPDATE tempchannels SET channel_id=%s WHERE guild_id=%s", (joinhub.id, guild_id))
                        await conn.commit()
                        return web.json_response({"success": True, "created": True, "hub_channel_id": str(joinhub.id), "category_id": str(category.id)}, status=200)
                    try:
                        await category.edit(overwrites=ovw, reason="Voicesetup Update")
                    except Exception:
                        pass
                    try:
                        await joinhub.edit(overwrites=ovw, reason="Voicesetup Update")
                    except Exception:
                        pass
                    return web.json_response({"success": True, "created": False, "hub_channel_id": str(joinhub.id), "category_id": str(category.id)}, status=200)
        except Exception:
            logger.exception("IPC tempvoice set failed (v2)")
            return web.json_response({"success": False, "code": "set_failed"}, status=500)

    async def _handle_tempvoice_disable2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channel_id FROM tempchannels WHERE guild_id=%s", (guild_id,))
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": True, "disabled": False}, status=200)
                    joinhub_id = int(row[0])
                    joinhub = g.get_channel(joinhub_id)
                    category = joinhub.category if isinstance(joinhub, discord.VoiceChannel) else None
                    try:
                        if joinhub:
                            await joinhub.delete(reason="Voicesetup entfernt")
                    except Exception:
                        pass
                    try:
                        if category:
                            for ch in list(category.channels):
                                try:
                                    await ch.delete(reason="Voicesetup entfernt")
                                except Exception:
                                    pass
                            await category.delete(reason="Voicesetup entfernt")
                    except Exception:
                        pass
                    await cur.execute("DELETE FROM tempchannels WHERE guild_id=%s", (guild_id,))
                    await cur.execute("DELETE FROM usertempchannels WHERE guildID=%s", (guild_id,))
                    await conn.commit()
            return web.json_response({"success": True, "disabled": True}, status=200)
        except Exception:
            logger.exception("IPC tempvoice disable failed (v2)")
            return web.json_response({"success": False, "code": "disable_failed"}, status=500)

    # =============================
    #           AutoReact v2
    # =============================

    async def _handle_autoreact_list2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channelID, emoji FROM autoreact WHERE guildID=%s", (guild_id,))
                    rows = await cur.fetchall() or []
            items = [{"channel_id": str(r[0]), "emoji": r[1]} for r in rows]
            return web.json_response({"success": True, "rules": items}, status=200)
        except Exception:
            logger.exception("IPC autoreact list failed (v2)")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_autoreact_set2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            emoji = (data.get("emoji") or "").strip()
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        if not emoji:
            return web.json_response({"success": False, "code": "invalid_emoji"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            ch = g.get_channel(channel_id)
            if ch is None:
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM autoreact WHERE guildID=%s AND channelID=%s", (guild_id, channel_id))
                    await cur.execute("INSERT INTO autoreact (guildID, channelID, emoji) VALUES (%s,%s,%s)", (guild_id, channel_id, emoji))
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC autoreact set failed (v2)")
            return web.json_response({"success": False, "code": "set_failed"}, status=500)

    async def _handle_autoreact_delete2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM autoreact WHERE guildID=%s AND channelID=%s", (guild_id, channel_id))
                    deleted = cur.rowcount or 0
            return web.json_response({"success": True, "deleted": int(deleted)}, status=200)
        except Exception:
            logger.exception("IPC autoreact delete failed (v2)")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    # =============================
    #        Community Goals v2
    # =============================

    async def _serialize_goal_v2(self, goal_row, cond_rows):
        status = str(goal_row[9] or ("active" if bool(goal_row[6]) else "paused"))
        conditions = []
        for condition in cond_rows:
            typ, target, progress = condition[:3]
            announced = bool(condition[3]) if len(condition) > 3 else False
            conditions.append({
                "type": str(typ), "target": int(target or 0), "current": int(progress or 0),
                "progress": int(progress or 0), "announced": announced,
            })
        return {
            "id": str(goal_row[0]), "goal_id": str(goal_row[0]),
            "guild_id": str(goal_row[1]), "started_at": int(goal_row[2] or 0),
            "ends_at": int(goal_row[3] or 0),
            "reward_role_id": str(goal_row[4]) if goal_row[4] else None,
            "reward_text": goal_row[5], "active": bool(goal_row[6]),
            "channel_id": str(goal_row[7]) if goal_row[7] else None,
            "message_id": str(goal_row[8]) if goal_row[8] else None,
            "status": status, "finished": status in {"completed", "expired", "cancelled"},
            "finished_at": int(goal_row[10]) if len(goal_row) > 10 and goal_row[10] else None,
            "created_by": str(goal_row[11]) if len(goal_row) > 11 and goal_row[11] else None,
            "reward_granted": bool(goal_row[12]) if len(goal_row) > 12 else False,
            "conditions": conditions,
        }

    async def _handle_goals_list2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            include_finished = bool(data.get("include_finished", True))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    where = "guild_id=%s" if include_finished else "guild_id=%s AND status NOT IN ('completed','expired','cancelled')"
                    await cur.execute(
                        f"SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,finished_at,created_by,reward_granted FROM community_goals WHERE {where} ORDER BY started_at DESC LIMIT 100",
                        (guild_id,),
                    )
                    rows = await cur.fetchall() or []
                    out = []
                    for row in rows:
                        await cur.execute(
                            "SELECT type,target,progress,announced FROM community_goal_conditions WHERE goal_id=%s ORDER BY id",
                            (int(row[0]),),
                        )
                        item = await self._serialize_goal_v2(row, await cur.fetchall() or [])
                        out.append(item)
            return web.json_response({"success": True, "goals": out}, status=200)
        except Exception:
            logger.exception("IPC goals list failed")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_goals_status2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,finished_at,created_by,reward_granted FROM community_goals WHERE guild_id=%s AND active=1 ORDER BY started_at DESC LIMIT 1",
                        (guild_id,),
                    )
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": True, "active_goal": None, "active": 0, "finished": 0}, status=200)
                    await cur.execute("SELECT type,target,progress,announced FROM community_goal_conditions WHERE goal_id=%s ORDER BY id", (int(row[0]),))
                    conditions = await cur.fetchall() or []
            item = await self._serialize_goal_v2(row, conditions)
            return web.json_response({"success": True, "active_goal": item, "active": 1}, status=200)
        except Exception:
            logger.exception("IPC goals status failed")
            return web.json_response({"success": False, "code": "status_failed"}, status=500)

    async def _handle_goals_create2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        allowed_types = {"messages", "voice_minutes", "xp", "levelups", "new_users", "ban_free", "commands_used"}
        try:
            guild_id = int(data.get("guild_id")); channel_id = int(data.get("channel_id")); ends_at = int(data.get("ends_at"))
            reward_role_id = int(data["reward_role_id"]) if data.get("reward_role_id") else None
            reward_text = str(data.get("reward_text") or "").strip() or None
            conditions = data.get("conditions") or []
            if not isinstance(conditions, list) or not conditions:
                raise ValueError()
            if ends_at <= int(time.time()):
                return web.json_response({"success": False, "code": "invalid_end_time"}, status=400)
            valid_conds = []
            seen = set()
            for item in conditions:
                typ = str(item.get("type") or "").strip()
                target = int(item.get("target"))
                if typ not in allowed_types or target <= 0 or typ in seen:
                    raise ValueError()
                seen.add(typ); valid_conds.append((typ, target))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        if guild is None:
            return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
        if not isinstance(channel, discord.TextChannel):
            return web.json_response({"success": False, "code": "channel_not_found"}, status=404)
        role = guild.get_role(reward_role_id) if reward_role_id else None
        if reward_role_id and role is None:
            return web.json_response({"success": False, "code": "role_not_found"}, status=400)
        message = None
        previous_goal = None
        previous_conditions = []
        try:
            from cogs.goals import build_goal_view
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,reward_granted FROM community_goals WHERE guild_id=%s AND active=1 AND status='active' ORDER BY started_at DESC LIMIT 1",
                        (guild_id,),
                    )
                    previous_goal = await cur.fetchone()
                    if previous_goal:
                        await cur.execute("SELECT type,target,progress FROM community_goal_conditions WHERE goal_id=%s ORDER BY id", (int(previous_goal[0]),))
                        previous_conditions = [(r[0], int(r[1]), int(r[2] or 0)) for r in (await cur.fetchall() or [])]
            message = await channel.send(view=build_goal_view([(t, v, 0) for t, v in valid_conds], reward_text, ends_at, role, "active", int(time.time())))
            now = int(time.time())
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("UPDATE community_goals SET active=0,status='paused' WHERE guild_id=%s AND active=1", (guild_id,))
                    await cur.execute(
                        "INSERT INTO community_goals (guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,created_by) VALUES (%s,%s,%s,%s,%s,1,%s,%s,'active',%s)",
                        (guild_id, now, ends_at, reward_role_id, reward_text, channel_id, message.id, int(data.get("created_by") or 0) or None),
                    )
                    goal_id = cur.lastrowid
                    for typ, target in valid_conds:
                        await cur.execute("INSERT INTO community_goal_conditions (goal_id,type,target,progress,announced) VALUES (%s,%s,%s,0,0)", (goal_id, typ, target))
                    await conn.commit()
            cog = self.bot.get_cog("CommunityGoalsCog")
            if cog:
                if previous_goal:
                    await cog._edit_public_message(previous_goal, previous_conditions, "paused")
                cog.start_goal_task(goal_id, guild_id, ends_at)
            return web.json_response({"success": True, "goal_id": str(goal_id), "message_id": str(message.id), "channel_id": str(channel_id)}, status=200)
        except Exception:
            if message:
                try: await message.delete()
                except Exception: pass
            logger.exception("IPC goals create failed")
            return web.json_response({"success": False, "code": "create_failed"}, status=500)

    async def _handle_goals_update2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        allowed_types = {"messages", "voice_minutes", "xp", "levelups", "new_users", "ban_free", "commands_used"}
        try:
            guild_id = int(data.get("guild_id")); goal_id = int(data.get("goal_id"))
            channel_id = int(data.get("channel_id")); ends_at = int(data.get("ends_at"))
            reward_role_id = int(data["reward_role_id"]) if data.get("reward_role_id") else None
            reward_text = str(data.get("reward_text") or "").strip() or None
            conditions = data.get("conditions") or []
            if ends_at <= int(time.time()) or not isinstance(conditions, list) or not conditions:
                raise ValueError()
            valid_conds=[]; seen=set()
            for item in conditions:
                typ=str(item.get("type") or "").strip(); target=int(item.get("target"))
                if typ not in allowed_types or target <= 0 or typ in seen: raise ValueError()
                seen.add(typ); valid_conds.append((typ,target))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        if guild is None or not isinstance(channel, discord.TextChannel):
            return web.json_response({"success": False, "code": "channel_not_found"}, status=404)
        role = guild.get_role(reward_role_id) if reward_role_id else None
        if reward_role_id and role is None:
            return web.json_response({"success": False, "code": "role_not_found"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT guild_id,channel_id,msg_id,active,status,started_at FROM community_goals WHERE id=%s", (goal_id,))
                    old = await cur.fetchone()
                    if not old or int(old[0]) != guild_id: return web.json_response({"success":False,"code":"not_found"},status=404)
                    if old[4] in ("completed","expired","cancelled"): return web.json_response({"success":False,"code":"already_finished"},status=409)
                    await cur.execute("SELECT type,target,progress FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                    old_conditions = {str(r[0]): int(r[2] or 0) for r in (await cur.fetchall() or [])}
            from cogs.goals import build_goal_view
            current = [(t, v, min(v, old_conditions.get(t, 0))) for t, v in valid_conds]
            view = build_goal_view(current, reward_text, ends_at, role, str(old[4]), int(old[5] or 0))
            new_message = None
            if int(old[1] or 0) != channel_id or int(old[2] or 0) == 0:
                new_message = await channel.send(view=view)
            else:
                old_channel = guild.get_channel(int(old[1]))
                if old_channel:
                    try:
                        old_message = await old_channel.fetch_message(int(old[2]))
                        await old_message.edit(content=None, embeds=[], view=view)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        new_message = await channel.send(view=view)
                else:
                    new_message = await channel.send(view=view)
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE community_goals SET channel_id=%s,msg_id=%s,ends_at=%s,reward_role_id=%s,reward_text=%s WHERE id=%s AND guild_id=%s",
                        (channel_id, new_message.id if new_message else int(old[2]), ends_at, reward_role_id, reward_text, goal_id, guild_id),
                    )
                    await cur.execute("DELETE FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                    for typ, target in valid_conds:
                        await cur.execute("INSERT INTO community_goal_conditions (goal_id,type,target,progress,announced) VALUES (%s,%s,%s,%s,%s)", (goal_id, typ, target, min(target, old_conditions.get(typ,0)), 1 if old_conditions.get(typ,0) >= target else 0))
                    await conn.commit()
            if new_message and old[1] and old[2]:
                try:
                    old_channel=guild.get_channel(int(old[1])); old_message=await old_channel.fetch_message(int(old[2])) if old_channel else None
                    if old_message: await old_message.delete()
                except Exception: pass
            cog=self.bot.get_cog("CommunityGoalsCog")
            if cog and bool(old[3]): cog.start_goal_task(goal_id,guild_id,ends_at)
            return web.json_response({"success":True,"goal_id":str(goal_id)},status=200)
        except Exception:
            logger.exception("IPC goals update failed")
            return web.json_response({"success":False,"code":"update_failed"},status=500)

    async def _handle_goals_delete2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id")); goal_id = int(data.get("goal_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT guild_id,channel_id,msg_id FROM community_goals WHERE id=%s", (goal_id,))
                    row=await cur.fetchone()
                    if not row or int(row[0]) != guild_id: return web.json_response({"success":False,"code":"not_found"},status=404)
                    await cur.execute("DELETE FROM community_goals WHERE id=%s AND guild_id=%s", (goal_id,guild_id))
                    await conn.commit()
            task=(self.bot.get_cog("CommunityGoalsCog").goal_tasks.get(goal_id) if self.bot.get_cog("CommunityGoalsCog") else None)
            if task and not task.done(): task.cancel()
            guild=self.bot.get_guild(guild_id)
            if guild and row[1] and row[2]:
                channel=guild.get_channel(int(row[1]))
                try:
                    message=await channel.fetch_message(int(row[2])) if channel else None
                    if message: await message.delete()
                except (discord.NotFound,discord.Forbidden,discord.HTTPException): pass
            return web.json_response({"success":True,"deleted":1},status=200)
        except Exception:
            logger.exception("IPC goals delete failed")
            return web.json_response({"success":False,"code":"delete_failed"},status=500)

    async def _handle_goals_activate2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data=await self._json(request)
        try:
            guild_id=int(data.get("guild_id")); goal_id=int(data.get("goal_id")); active=bool(data.get("active",True))
        except Exception:
            return web.json_response({"success":False,"code":"invalid_payload"},status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT ends_at,status FROM community_goals WHERE id=%s AND guild_id=%s",(goal_id,guild_id))
                    row=await cur.fetchone()
                    if not row: return web.json_response({"success":False,"code":"not_found"},status=404)
                    if row[1] in ("completed","expired","cancelled"): return web.json_response({"success":False,"code":"already_finished"},status=409)
                    if active:
                        await cur.execute("UPDATE community_goals SET active=0,status='paused' WHERE guild_id=%s AND active=1",(guild_id,))
                    await cur.execute("UPDATE community_goals SET active=%s,status=%s WHERE id=%s AND guild_id=%s",(1 if active else 0,"active" if active else "paused",goal_id,guild_id))
                    await conn.commit()
            cog=self.bot.get_cog("CommunityGoalsCog")
            if cog:
                if active: cog.start_goal_task(goal_id,guild_id,int(row[0]))
                else:
                    task=cog.goal_tasks.get(goal_id)
                    if task and not task.done(): task.cancel()
                goal, rows=await cog._get_goal_snapshot(goal_id)
                if goal:
                    conditions,_=await cog._current_conditions(goal,rows)
                    await cog._edit_public_message(goal,conditions,"active" if active else "paused")
            return web.json_response({"success":True,"active":active,"status":"active" if active else "paused"},status=200)
        except Exception:
            logger.exception("IPC goals activate failed")
            return web.json_response({"success":False,"code":"activate_failed"},status=500)

    async def _handle_goals_finish2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success":False,"code":"unauthorized"},status=401)
        data=await self._json(request)
        try: guild_id=int(data.get("guild_id")); goal_id=int(data.get("goal_id"))
        except Exception: return web.json_response({"success":False,"code":"invalid_payload"},status=400)
        cog=self.bot.get_cog("CommunityGoalsCog")
        try:
            goal,_=await cog._get_goal_snapshot(goal_id) if cog else (None,[])
            if not goal or int(goal[1]) != guild_id: return web.json_response({"success":False,"code":"not_found"},status=404)
            await cog._finalize_goal(goal_id,"cancelled")
            task=cog.goal_tasks.get(goal_id)
            if task and not task.done(): task.cancel()
            return web.json_response({"success":True,"status":"cancelled"},status=200)
        except Exception:
            logger.exception("IPC goals finish failed")
            return web.json_response({"success":False,"code":"finish_failed"},status=500)

    # =============================
    #            Counting v2
    # =============================

    async def _handle_counting_get2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channelID, number FROM counter WHERE guildID=%s", (guild_id,))
                    row = await cur.fetchone()
            if not row:
                return web.json_response({"success": True, "data": {"enabled": False, "channel_id": None, "current": None}}, status=200)
            return web.json_response({"success": True, "data": {"enabled": True, "channel_id": str(row[0]), "current": int(row[1] or 1)}}, status=200)
        except Exception:
            logger.exception("IPC counting get failed (v2)")
            return web.json_response({"success": False, "code": "get_failed"}, status=500)

    async def _handle_counting_set2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            ch = g.get_channel(channel_id)
            if ch is None:
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM counter WHERE guildID=%s", (guild_id,))
                    await cur.execute("INSERT INTO counter (guildID, channelID, number) VALUES (%s,%s,%s)", (guild_id, channel_id, 1))
            return web.json_response({"success": True, "channel_id": str(channel_id)}, status=200)
        except Exception:
            logger.exception("IPC counting set failed (v2)")
            return web.json_response({"success": False, "code": "set_failed"}, status=500)

    async def _handle_counting_disable2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM counter WHERE guildID=%s", (guild_id,))
                    deleted = cur.rowcount or 0
            return web.json_response({"success": True, "disabled": bool(deleted > 0)}, status=200)
        except Exception:
            logger.exception("IPC counting disable failed (v2)")
            return web.json_response({"success": False, "code": "disable_failed"}, status=500)

    # =============================
    #            Notifier
    # =============================

    async def _handle_notifier_subscribe(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response(
                {"success": False, "code": "unauthorized"},
                status=401,
            )

        data = await self._json(request)
        if not isinstance(data, dict):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            platform = data.get("platform")
            content_id = data.get("content_id")
            ping_role_id = data.get("ping_role_id")

            if isinstance(data.get("guild_id"), bool):
                raise ValueError
            if isinstance(data.get("channel_id"), bool):
                raise ValueError
            if isinstance(ping_role_id, bool):
                raise ValueError

            if ping_role_id is not None:
                ping_role_id = int(ping_role_id)

            if not isinstance(platform, str):
                raise ValueError
            if not isinstance(content_id, str):
                raise ValueError

            platform = platform.strip().lower()
            content_id = content_id.strip()

            if (
                    guild_id <= 0
                    or channel_id <= 0
                    or (ping_role_id is not None and ping_role_id <= 0)
                    or platform not in {"youtube", "twitch"}
                    or not content_id
                    or len(content_id) > 255
            ):
                raise ValueError

        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        cog = self.bot.get_cog("Notifier")
        if cog is None:
            return web.json_response(
                {"success": False, "code": "cog_unavailable"},
                status=503,
            )

        if platform == "youtube":
            try:
                resolved_id = await cog._resolve_youtube_channel_id(content_id)
            except Exception:
                logger.exception("[Notifier] YouTube channel resolution failed")
                return web.json_response(
                    {"success": False, "code": "youtube_resolution_failed"},
                    status=502,
                )

            if not resolved_id:
                return web.json_response(
                    {"success": False, "code": "youtube_channel_not_found"},
                    status=400,
                )

            content_id = resolved_id

        elif platform == "twitch":
            content_id = content_id.lower()

        try:
            await cog.subscribe(
                guild_id,
                platform,
                channel_id,
                content_id,
                ping_role_id,
            )

            # Wichtig: Den globalen Plattformstatus NICHT verändern.
            return web.json_response(
                {
                    "success": True,
                    "content_id": content_id,
                },
                status=200,
            )

        except Exception:
            logger.exception("[Notifier] Subscribe failed")
            return web.json_response(
                {"success": False, "code": "subscribe_failed"},
                status=500,
            )


    async def _handle_notifier_update(self, request: web.Request) -> web.Response:
        """Bearbeitet ein bestehendes YouTube-/Twitch-Abo atomar über das Notifier-Cog."""
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)

        data = await self._json(request)
        if not isinstance(data, dict):
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        try:
            guild_id = data.get("guild_id")
            old_channel_id = data.get("old_channel_id")
            new_channel_id = data.get("channel_id")
            ping_role_id = data.get("ping_role_id")
            if any(isinstance(v, bool) for v in (guild_id, old_channel_id, new_channel_id)):
                raise ValueError
            guild_id = int(guild_id)
            old_channel_id = int(old_channel_id)
            new_channel_id = int(new_channel_id)
            if ping_role_id is not None:
                if isinstance(ping_role_id, bool):
                    raise ValueError
                ping_role_id = int(ping_role_id)

            platform = data.get("platform")
            old_content_id = data.get("old_content_id")
            new_content_id = data.get("content_id")
            if not isinstance(platform, str) or not isinstance(old_content_id, str) or not isinstance(new_content_id, str):
                raise ValueError
            platform = platform.strip().lower()
            old_content_id = old_content_id.strip()
            new_content_id = new_content_id.strip()

            if (
                guild_id <= 0 or old_channel_id <= 0 or new_channel_id <= 0
                or (ping_role_id is not None and ping_role_id <= 0)
                or platform not in {"youtube", "twitch"}
                or not old_content_id or not new_content_id
                or len(old_content_id) > 255 or len(new_content_id) > 255
            ):
                raise ValueError
        except (TypeError, ValueError):
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

        try:
            target_channel = guild.get_channel(new_channel_id)
            if target_channel is None:
                target_channel = await guild.fetch_channel(new_channel_id)
        except Exception:
            target_channel = None
        if target_channel is None or getattr(target_channel, "guild", None) is None or target_channel.guild.id != guild_id:
            return web.json_response({"success": False, "code": "invalid_channel"}, status=400)

        if ping_role_id is not None:
            role = guild.get_role(ping_role_id)
            if role is None or role.is_default():
                return web.json_response({"success": False, "code": "invalid_role"}, status=400)

        cog = self.bot.get_cog("Notifier")
        if cog is None:
            return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)

        if platform == "youtube":
            try:
                resolved_id = await cog._resolve_youtube_channel_id(new_content_id)
            except Exception:
                logger.exception("[Notifier] YouTube update resolution failed")
                return web.json_response({"success": False, "code": "youtube_resolution_failed"}, status=502)
            if not resolved_id:
                return web.json_response({"success": False, "code": "youtube_channel_not_found"}, status=400)
            new_content_id = resolved_id
        else:
            old_content_id = old_content_id.lower()
            new_content_id = new_content_id.lower()

        try:
            updated = await cog.update_subscription(
                guild_id,
                platform,
                old_channel_id,
                old_content_id,
                new_channel_id,
                new_content_id,
                ping_role_id,
            )
            if not updated:
                return web.json_response({"success": False, "code": "subscription_not_found"}, status=404)
            return web.json_response({
                "success": True,
                "platform": platform,
                "channel_id": str(new_channel_id),
                "content_id": new_content_id,
                "ping_role_id": str(ping_role_id) if ping_role_id is not None else None,
            }, status=200)
        except Exception as exc:
            # Ein Zielschlüssel kann bereits durch ein anderes Abo belegt sein.
            if "duplicate" in str(exc).lower() or "1062" in str(exc):
                return web.json_response({"success": False, "code": "subscription_already_exists"}, status=409)
            logger.exception("[Notifier] Subscription update failed")
            return web.json_response({"success": False, "code": "subscription_update_failed"}, status=500)

    async def _handle_notifier_unsubscribe(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response(
                {"success": False, "code": "unauthorized"},
                status=401,
            )

        data = await self._json(request)
        if not isinstance(data, dict):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            platform = data.get("platform")
            content_id = data.get("content_id")

            if isinstance(data.get("guild_id"), bool):
                raise ValueError
            if isinstance(data.get("channel_id"), bool):
                raise ValueError

            if not isinstance(platform, str):
                raise ValueError
            if not isinstance(content_id, str):
                raise ValueError

            platform = platform.strip().lower()
            content_id = content_id.strip()

            if (
                    guild_id <= 0
                    or channel_id <= 0
                    or platform not in {"youtube", "twitch"}
                    or not content_id
                    or len(content_id) > 255
            ):
                raise ValueError

        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        cog = self.bot.get_cog("Notifier")
        if cog is None:
            return web.json_response(
                {"success": False, "code": "cog_unavailable"},
                status=503,
            )

        if platform == "youtube":
            try:
                resolved_id = await cog._resolve_youtube_channel_id(content_id)
            except Exception:
                logger.exception("[Notifier] YouTube deletion resolution failed")
                return web.json_response(
                    {"success": False, "code": "youtube_resolution_failed"},
                    status=502,
                )

            if not resolved_id:
                return web.json_response(
                    {"success": False, "code": "youtube_channel_not_found"},
                    status=400,
                )

            content_id = resolved_id

        elif platform == "twitch":
            content_id = content_id.lower()

        try:
            deleted = await cog.delete_subscription(
                guild_id,
                platform,
                channel_id,
                content_id,
            )

            return web.json_response(
                {
                    "success": True,
                    "deleted": int(deleted),
                },
                status=200,
            )

        except Exception:
            logger.exception("[Notifier] Unsubscribe failed")
            return web.json_response(
                {"success": False, "code": "unsubscribe_failed"},
                status=500,
            )

    async def _handle_notifier_list(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response(
                {"success": False, "code": "unauthorized"},
                status=401,
            )

        data = await self._json(request)
        if not isinstance(data, dict):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        try:
            guild_id = int(data.get("guild_id"))
            if isinstance(data.get("guild_id"), bool) or guild_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        try:
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT discord_channel_id,
                           platform,
                           content_id,
                           ping_role_id,
                           last_item_id,
                           last_sent_at,
                           enabled
                    FROM subscriptions
                    WHERE guild_id = %s
                    ORDER BY platform, content_id
                    """,
                    (str(guild_id),),
                )
                rows = await cur.fetchall()

            subscriptions = []

            for row in rows:
                (
                    channel_id,
                    platform,
                    content_id,
                    ping_role_id,
                    last_item_id,
                    last_sent_at,
                    enabled,
                ) = row

                subscriptions.append({
                    "channel_id": str(channel_id),
                    "platform": platform,
                    "content_id": content_id,
                    "ping_role_id": (
                        str(ping_role_id) if ping_role_id is not None else None
                    ),
                    "last_item_id": last_item_id,
                    "last_sent_at": (
                        int(last_sent_at.timestamp())
                        if last_sent_at else None
                    ),
                    "enabled": bool(enabled),
                })

            return web.json_response(
                {
                    "success": True,
                    "subscriptions": subscriptions,
                },
                status=200,
            )

        except Exception:
            logger.exception("[Notifier] Subscription list failed")
            return web.json_response(
                {"success": False, "code": "list_failed"},
                status=500,
            )

    async def _handle_notifier_enable(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response(
                {"success": False, "code": "unauthorized"},
                status=401,
            )

        data = await self._json(request)

        if not isinstance(data, dict):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        guild_id = data.get("guild_id")
        platform = data.get("platform")
        enabled = data.get("enabled")

        if isinstance(guild_id, bool):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        try:
            guild_id = int(guild_id)
        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        if (
                guild_id <= 0
                or not isinstance(platform, str)
                or platform.strip().lower() not in {"youtube", "twitch"}
                or not isinstance(enabled, bool)
        ):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        platform = platform.strip().lower()

        cog = self.bot.get_cog("Notifier")
        if cog is None:
            return web.json_response(
                {"success": False, "code": "cog_unavailable"},
                status=503,
            )

        try:
            await cog.set_enabled(guild_id, platform, enabled)

            return web.json_response(
                {
                    "success": True,
                    "enabled": enabled,
                },
                status=200,
            )

        except Exception:
            logger.exception("[Notifier] Platform enable failed")
            return web.json_response(
                {"success": False, "code": "enable_failed"},
                status=500,
            )

    async def _handle_notifier_subscription_enable(
        self,
        request: web.Request,
    ) -> web.Response:
        if not self._auth(request):
            return web.json_response(
                {"success": False, "code": "unauthorized"},
                status=401,
            )

        data = await self._json(request)

        if not isinstance(data, dict):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        guild_id = data.get("guild_id")
        channel_id = data.get("channel_id")
        platform = data.get("platform")
        content_id = data.get("content_id")
        enabled = data.get("enabled")

        try:
            if isinstance(guild_id, bool) or isinstance(channel_id, bool):
                raise ValueError

            guild_id = int(guild_id)
            channel_id = int(channel_id)

            if (
                guild_id <= 0
                or channel_id <= 0
                or not isinstance(platform, str)
                or not isinstance(content_id, str)
                or not isinstance(enabled, bool)
            ):
                raise ValueError

            platform = platform.strip().lower()
            content_id = content_id.strip()

            if (
                platform not in {"youtube", "twitch"}
                or not content_id
                or len(content_id) > 255
            ):
                raise ValueError

        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "code": "invalid_payload"},
                status=400,
            )

        cog = self.bot.get_cog("Notifier")
        if cog is None:
            return web.json_response(
                {"success": False, "code": "cog_unavailable"},
                status=503,
            )

        if platform == "youtube":
            try:
                resolved_id = await cog._resolve_youtube_channel_id(content_id)
            except Exception:
                logger.exception("[Notifier] YouTube status resolution failed")
                return web.json_response(
                    {"success": False, "code": "youtube_resolution_failed"},
                    status=502,
                )

            if not resolved_id:
                return web.json_response(
                    {"success": False, "code": "youtube_channel_not_found"},
                    status=400,
                )

            content_id = resolved_id

        elif platform == "twitch":
            content_id = content_id.lower()

        try:
            updated = await cog.set_subscription_enabled(
                guild_id,
                platform,
                channel_id,
                content_id,
                enabled,
            )

            if not updated:
                return web.json_response(
                    {"success": False, "code": "subscription_not_found"},
                    status=404,
                )

            return web.json_response(
                {
                    "success": True,
                    "enabled": enabled,
                    "content_id": content_id,
                },
                status=200,
            )

        except Exception:
            logger.exception("[Notifier] Individual subscription toggle failed")
            return web.json_response(
                {"success": False, "code": "subscription_enable_failed"},
                status=500,
            )

    async def _handle_notifier_enabled_get(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            platform = str(data.get("platform") or "").lower()
            if platform not in {"youtube", "twitch"}:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            cog = self.bot.get_cog("Notifier")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            enabled = await cog.is_enabled(guild_id, platform)
            return web.json_response({"success": True, "enabled": bool(enabled)}, status=200)
        except Exception:
            logger.exception("IPC notifier enabled_get failed")
            return web.json_response({"success": False, "code": "enabled_get_failed"}, status=500)

    async def _handle_notifier_resolve(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))  # aktuell ungenutzt, behalten für spätere policy/pricing
            platform = str(data.get("platform") or "").lower()
            content_id = (data.get("content_id") or "").strip()
            if platform not in {"youtube", "twitch"} or not content_id:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            cog = self.bot.get_cog("Notifier")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            name = await cog.resolve_channel_name(platform, content_id)
            return web.json_response({"success": True, "name": name}, status=200)
        except Exception:
            logger.exception("IPC notifier resolve failed")
            return web.json_response({"success": False, "code": "resolve_failed"}, status=500)

    # =============================
    #         Tags (v2)
    # =============================

    async def _handle_tags_list2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT tagname, tagoutput FROM tags WHERE guildID=%s ORDER BY tagname ASC", (guild_id,))
                    rows = await cur.fetchall() or []
            items = [{"name": r[0], "content": r[1]} for r in rows]
            return web.json_response({"success": True, "tags": items}, status=200)
        except Exception:
            logger.exception("IPC tags list failed")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_tags_get2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            name = (data.get("name") or "").strip()
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT tagname, tagoutput FROM tags WHERE guildID=%s AND tagname=%s", (guild_id, name))
                    row = await cur.fetchone()
            if not row:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            return web.json_response({"success": True, "tag": {"name": row[0], "content": row[1]}}, status=200)
        except Exception:
            logger.exception("IPC tags get failed")
            return web.json_response({"success": False, "code": "get_failed"}, status=500)

    async def _handle_tags_set2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            name = (data.get("name") or "").strip()
            content = (data.get("content") or "").strip()
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        if not name or not content:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1 FROM tags WHERE guildID=%s AND tagname=%s", (guild_id, name))
                    exists = await cur.fetchone()
                    if exists:
                        await cur.execute("UPDATE tags SET tagoutput=%s WHERE guildID=%s AND tagname=%s", (content, guild_id, name))
                    else:
                        await cur.execute("INSERT INTO tags (guildID, tagname, tagoutput) VALUES (%s,%s,%s)", (guild_id, name, content))
                    await conn.commit()
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC tags set failed")
            return web.json_response({"success": False, "code": "set_failed"}, status=500)

    async def _handle_tags_delete2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            name = (data.get("name") or "").strip()
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("DELETE FROM tags WHERE guildID=%s AND tagname=%s", (guild_id, name))
                    deleted = cur.rowcount or 0
                    await conn.commit()
            if deleted <= 0:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            return web.json_response({"success": True, "deleted": int(deleted)}, status=200)
        except Exception:
            logger.exception("IPC tags delete failed")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    # =============================
    #         Birthday (v2)
    # =============================

    def _birthday_defaults2(self):
        return {
            "channel_id": None,
            "message_template": "Alles Gute zum Geburtstag, {mention}!",
            "send_hour": 9,
            "send_minute": 0,
            "tz_name": "Europe/Berlin",
            "use_embed": True,
            "enabled": True,
        }

    async def _handle_birthday_get2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            out = self._birthday_defaults2()
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT channel_id, message_template, send_hour, send_minute, tz_name, use_embed, enabled FROM birthday_settings WHERE guild_id=%s",
                        (guild_id,)
                    )
                    row = await cur.fetchone()
            if row:
                out = {
                    "channel_id": (str(row[0]) if row[0] else None),
                    "message_template": row[1] or out["message_template"],
                    "send_hour": int(row[2] if row[2] is not None else out["send_hour"]),
                    "send_minute": int(row[3] if row[3] is not None else out["send_minute"]),
                    "tz_name": row[4] or out["tz_name"],
                    "use_embed": bool(int(row[5]) if row[5] is not None else (1 if out["use_embed"] else 0)),
                    "enabled": bool(int(row[6]) if row[6] is not None else (1 if out["enabled"] else 0)),
                }
            return web.json_response({"success": True, "config": out}, status=200)
        except Exception:
            logger.exception("IPC birthday get failed")
            return web.json_response({"success": False, "code": "get_failed"}, status=500)

    async def _handle_birthday_set2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        ch = data.get("channel_id")
        channel_id = int(ch) if ch is not None else None
        msg_tpl = data.get("message_template")
        send_hour = data.get("send_hour")
        send_minute = data.get("send_minute")
        tz_name = data.get("tz_name")
        use_embed = data.get("use_embed")
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO birthday_settings (guild_id, channel_id, message_template, send_hour, send_minute, tz_name, use_embed, enabled) VALUES (%s,%s,%s,%s,%s,%s,%s,1) ON DUPLICATE KEY UPDATE guild_id=guild_id",
                        (guild_id, None, "", 9, 0, "Europe/Berlin", 1)
                    )
                    if channel_id is not None:
                        await cur.execute("UPDATE birthday_settings SET channel_id=%s WHERE guild_id=%s", (channel_id, guild_id))
                    if isinstance(msg_tpl, str):
                        await cur.execute("UPDATE birthday_settings SET message_template=%s WHERE guild_id=%s", (msg_tpl, guild_id))
                    if send_hour is not None and send_minute is not None:
                        await cur.execute("UPDATE birthday_settings SET send_hour=%s, send_minute=%s WHERE guild_id=%s", (int(send_hour), int(send_minute), guild_id))
                    if isinstance(tz_name, str) and tz_name:
                        await cur.execute("UPDATE birthday_settings SET tz_name=%s WHERE guild_id=%s", (tz_name, guild_id))
                    if use_embed is not None:
                        await cur.execute("UPDATE birthday_settings SET use_embed=%s WHERE guild_id=%s", (1 if bool(use_embed) else 0, guild_id))
                    await conn.commit()
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC birthday set failed")
            return web.json_response({"success": False, "code": "set_failed"}, status=500)

    async def _handle_birthday_enabled2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            enabled = bool(data.get("enabled", True))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO birthday_settings (guild_id, enabled) VALUES (%s, %s) ON DUPLICATE KEY UPDATE enabled=VALUES(enabled)",
                        (guild_id, 1 if enabled else 0)
                    )
                    await conn.commit()
            return web.json_response({"success": True, "enabled": enabled}, status=200)
        except Exception:
            logger.exception("IPC birthday enabled failed")
            return web.json_response({"success": False, "code": "enable_failed"}, status=500)

    # ------ Giveaways: class-level handlers (v2) ------

    async def _handle_gw_create2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        msg = None
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            creator_id = int(data.get("creator_id") or 0)
            prize = str(data.get("prize") or "").strip()
            winners = int(data.get("winners") or 1)
            duration_seconds = int(data.get("duration_seconds") or 0)
            ends_at_ts = int(data.get("ends_at") or 0)
            role_name = str(data.get("role_name") or "").strip() or None
            level_req = data.get("level")
            level_req = int(level_req) if level_req is not None else None
            messages_required = data.get("messages_required")
            messages_required = int(messages_required) if messages_required is not None else None

            if not guild_id or not channel_id or not prize or not 1 <= winners <= 20:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            if level_req is not None and level_req < 1:
                return web.json_response({"success": False, "code": "invalid_level"}, status=400)
            if messages_required is not None and messages_required < 1:
                return web.json_response({"success": False, "code": "invalid_messages_required"}, status=400)

            from datetime import datetime, timedelta, timezone
            from cogs.giveaway import GiveawayButton, build_giveaway_embed, gwtimes

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            channel = guild.get_channel(channel_id)
            if channel is None or not isinstance(channel, discord.TextChannel):
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)

            now = datetime.now(timezone.utc)
            if ends_at_ts > 0:
                end_dt = datetime.fromtimestamp(ends_at_ts, tz=timezone.utc)
            elif duration_seconds > 0:
                end_dt = now + timedelta(seconds=duration_seconds)
            else:
                return web.json_response({"success": False, "code": "invalid_time"}, status=400)
            if end_dt <= now:
                return web.json_response({"success": False, "code": "end_time_must_be_future"}, status=400)

            creator = guild.get_member(creator_id) if creator_id else None
            if creator is None and creator_id:
                creator = self.bot.get_user(creator_id)

            embed = build_giveaway_embed(
                guild=guild,
                creator=creator,
                prize=prize,
                winners=winners,
                end_dt=end_dt,
                participant_count=0,
                role_name=role_name,
                level=level_req,
                messages_required=messages_required,
            )
            msg = await channel.send(
                "🎉 **Neues Gewinnspiel** 🎉",
                embed=embed,
                view=GiveawayButton(self.bot),
            )

            try:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            """
                            INSERT INTO giveaway_active
                                (guildID, creatorID, channelID, entrys, messageID, prize,
                                 winners, time, role, role_name, level, messages_required, ended)
                            VALUES (%s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s, 0)
                            """,
                            (
                                guild.id,
                                creator_id or getattr(self.bot.user, "id", 0),
                                channel.id,
                                msg.id,
                                prize,
                                winners,
                                int(end_dt.timestamp()),
                                "Not Set",
                                role_name,
                                level_req,
                                messages_required,
                            ),
                        )
                        await cur.execute(
                            "SELECT COALESCE(MAX(gwID), 0) + 1 FROM giveway_ids WHERE guildID = %s",
                            (guild.id,),
                        )
                        next_gw_id = int((await cur.fetchone())[0] or 1)
                        await cur.execute(
                            "INSERT INTO giveway_ids (guildID, gwID, messageID) VALUES (%s, %s, %s)",
                            (guild.id, next_gw_id, msg.id),
                        )
                    await conn.commit()
            except Exception:
                try:
                    await msg.delete()
                except Exception:
                    logger.exception("Could not remove giveaway message after database failure")
                raise

            self.bot.loop.create_task(gwtimes(self.bot, end_dt, msg.id))
            return web.json_response(
                {
                    "success": True,
                    "message_id": str(msg.id),
                    "channel_id": str(channel.id),
                    "ends_at": int(end_dt.timestamp()),
                },
                status=200,
            )
        except Exception:
            logger.exception("IPC giveaway create failed")
            return web.json_response({"success": False, "code": "create_failed"}, status=500)

    async def _handle_gw_end2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            message_id = int(data.get("message_id"))
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT ended FROM giveaway_active WHERE messageID=%s AND guildID=%s",
                        (message_id, guild_id),
                    )
                    row = await cur.fetchone()
            if not row:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            if int(row[0]):
                return web.json_response({"success": False, "code": "already_ended"}, status=409)

            from datetime import datetime, timezone
            from cogs.giveaway import gwtimes

            # Derselbe Abschlussablauf wie beim automatischen Timer:
            # Gewinnerauslosung, DMs und finales Astra-Embed.
            await gwtimes(self.bot, datetime.now(timezone.utc), message_id)

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT ended FROM giveaway_active WHERE messageID=%s AND guildID=%s",
                        (message_id, guild_id),
                    )
                    final_row = await cur.fetchone()
            if not final_row or not int(final_row[0]):
                return web.json_response({"success": False, "code": "end_failed"}, status=500)
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC giveaway end failed")
            return web.json_response({"success": False, "code": "end_failed"}, status=500)

    async def _handle_gw_cancel2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            message_id = int(data.get("message_id"))
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT channelID, ended FROM giveaway_active WHERE messageID=%s AND guildID=%s",
                        (message_id, guild_id),
                    )
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": False, "code": "not_found"}, status=404)
                    channel_id, ended = int(row[0]), bool(row[1])
                    if ended:
                        return web.json_response({"success": False, "code": "already_ended"}, status=409)
                    await cur.execute(
                        "UPDATE giveaway_active SET ended=1 WHERE messageID=%s AND guildID=%s",
                        (message_id, guild_id),
                    )
                    await cur.execute("DELETE FROM giveway_ids WHERE messageID=%s", (message_id,))
                    await cur.execute("DELETE FROM giveaway_entrys WHERE messageID=%s", (message_id,))
                await conn.commit()

            guild = self.bot.get_guild(guild_id)
            channel = guild.get_channel(channel_id) if guild else None
            if channel:
                try:
                    message = await channel.fetch_message(message_id)
                    await message.edit(content="`🚫` Gewinnspiel abgebrochen `🚫`", view=None)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.warning("Could not update canceled giveaway message %s", message_id)
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC giveaway cancel failed")
            return web.json_response({"success": False, "code": "cancel_failed"}, status=500)

    async def _handle_gw_reroll2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            message_id = int(data.get("message_id"))
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT channelID, prize, winners, time, ended, role, role_name,
                               level, messages_required
                        FROM giveaway_active WHERE messageID=%s AND guildID=%s
                        """,
                        (message_id, guild_id),
                    )
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": False, "code": "not_found"}, status=404)
                    channel_id, prize, winners, end_ts, ended, role_raw, role_name, level_raw, messages_raw = row
                    if not int(ended):
                        return web.json_response({"success": False, "code": "still_active"}, status=409)
                    await cur.execute(
                        "SELECT userID FROM giveaway_entrys WHERE messageID=%s AND guildID=%s",
                        (message_id, guild_id),
                    )
                    participant_ids = [int(item[0]) for item in await cur.fetchall()]

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            from datetime import datetime, timezone
            from cogs.giveaway import _to_int_or_none
            role_id = _to_int_or_none(role_raw)
            level_req = _to_int_or_none(level_raw)
            messages_required = _to_int_or_none(messages_raw)
            target_role = guild.get_role(role_id) if role_id else None
            if target_role is None and role_name:
                target_role = discord.utils.find(
                    lambda role: role.name.casefold() == str(role_name).casefold(),
                    guild.roles,
                )

            valid_ids = []
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    for user_id in participant_ids:
                        member = guild.get_member(user_id)
                        if member is None:
                            try:
                                member = await guild.fetch_member(user_id)
                            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                                continue
                        if (role_id or role_name) and (target_role is None or target_role not in member.roles):
                            continue
                        if level_req is not None:
                            await cur.execute(
                                "SELECT user_level FROM levelsystem WHERE client_id=%s AND guild_id=%s",
                                (user_id, guild_id),
                            )
                            level_row = await cur.fetchone()
                            if not level_row or int(level_row[0] or 0) < level_req:
                                continue
                        if messages_required is not None:
                            await cur.execute(
                                "SELECT count FROM user_message_counts WHERE guildID=%s AND userID=%s",
                                (guild_id, user_id),
                            )
                            messages_row = await cur.fetchone()
                            if messages_row and int(messages_row[0] or 0) < messages_required:
                                continue
                        valid_ids.append(user_id)

            if not valid_ids:
                return web.json_response({"success": False, "code": "no_valid_entries"}, status=400)

            import random
            chosen = random.sample(valid_ids, k=min(int(winners), len(valid_ids)))
            channel = guild.get_channel(int(channel_id))
            if channel is None:
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)

            mentions = []
            for user_id in chosen:
                user = self.bot.get_user(user_id)
                if user is None:
                    try:
                        user = await self.bot.fetch_user(user_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        user = None
                if user is None:
                    continue
                mentions.append(user.mention)
                try:
                    end_dt = datetime.fromtimestamp(int(end_ts), tz=timezone.utc)
                    dm_embed = discord.Embed(
                        title=" ",
                        description=(
                            f"🏆 Preis: {prize}\n"
                            "`🤖` [Astra Einladen](https://discord.com/oauth2/authorize?client_id=1113403511045107773&permissions=2255511571262711&integration_type=0&scope=bot+applications.commands)\n\n"
                            f"`🎉` Du hast ein Gewinnspiel auf [{guild.name}](https://discord.com/channels/{guild_id}/{channel_id}/{message_id}) gewonnen.\n"
                            f"`⏰` Das Gewinnspiel endete {discord.utils.format_dt(end_dt, 'R')}"
                        ),
                        colour=discord.Colour.yellow(),
                    )
                    if guild.icon:
                        dm_embed.set_thumbnail(url=guild.icon.url)
                    await user.send(
                        "<:Astra_herz:1141303857855594527> **Du hast ein Gewinnspiel gewonnen! Herzlichen Glückwunsch.**",
                        embed=dm_embed,
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

            if mentions:
                await channel.send(
                    f"<:Astra_gw1:1141303852889550928> Neue Gewinner (Reroll): {', '.join(mentions)}"
                )
            return web.json_response({"success": True, "winners": [str(uid) for uid in chosen]}, status=200)
        except Exception:
            logger.exception("IPC giveaway reroll failed")
            return web.json_response({"success": False, "code": "reroll_failed"}, status=500)

    async def _handle_gw_list2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            include_ended = bool(data.get("include_ended", False))
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    if include_ended:
                        await cur.execute(
                            """
                            SELECT ga.guildID, ga.channelID, ga.messageID, ga.prize,
                                   ga.winners, ga.time, ga.ended,
                                   (SELECT COUNT(*) FROM giveaway_entrys ge WHERE ge.messageID=ga.messageID)
                            FROM giveaway_active ga
                            WHERE ga.guildID=%s AND ga.ended=1
                            ORDER BY ga.time DESC
                            """,
                            (guild_id,),
                        )
                    else:
                        await cur.execute(
                            """
                            SELECT ga.guildID, ga.channelID, ga.messageID, ga.prize,
                                   ga.winners, ga.time, ga.ended,
                                   (SELECT COUNT(*) FROM giveaway_entrys ge WHERE ge.messageID=ga.messageID)
                            FROM giveaway_active ga
                            WHERE ga.guildID=%s AND ga.ended=0
                            ORDER BY ga.time ASC
                            """,
                            (guild_id,),
                        )
                    rows = await cur.fetchall()
            data_out = [
                {
                    "id": str(r[2]),
                    "guild_id": str(r[0]),
                    "channel_id": str(r[1]),
                    "message_id": str(r[2]),
                    "prize": r[3],
                    "winners": int(r[4]),
                    "winner_count": int(r[4]),
                    "ends_at": int(r[5]),
                    "ended": bool(int(r[6])),
                    "participant_count": int(r[7] or 0),
                } for r in rows
            ]
            return web.json_response({"success": True, "giveaways": data_out}, status=200)
        except Exception:
            logger.exception("IPC giveaway list failed")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    # ------ Backups: class-level handlers (v2) ------

    async def _handle_backup_create2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            cog = self.bot.get_cog("BackupCog")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            payload = await cog._snapshot_guild(g)
            code = await cog._store_backup(guild_id, payload)
            return web.json_response({"success": True, "code": code}, status=200)
        except Exception:
            logger.exception("IPC backup create failed")
            return web.json_response({"success": False, "code": "create_failed"}, status=500)

    async def _handle_backup_list2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT code, created_at, includes, version, size_bytes FROM backups WHERE guild_id=%s ORDER BY created_at DESC",
                    (guild_id,),
                )
                rows = await cur.fetchall()
            out = [
                {
                    "code": r[0],
                    "created_at": int(getattr(r[1], "timestamp", lambda: 0)()),
                    "includes": r[2],
                    "version": int(r[3]),
                    "size_bytes": int(r[4]),
                }
                for r in rows
            ]
            return web.json_response({"success": True, "backups": out}, status=200)
        except Exception:
            logger.exception("IPC backup list failed")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_backup_detail2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            code = (data.get("code") or "").strip()
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT code, guild_id, created_at, includes, version, size_bytes, `hash` FROM backups WHERE code=%s",
                    (code,),
                )
                row = await cur.fetchone()
            if not row or int(row[1]) != guild_id:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            # Hash ggf. in hex serialisieren (BINARY(16) in DB)
            _hash = row[6]
            try:
                hash_hex = _hash.hex() if isinstance(_hash, (bytes, bytearray, memoryview)) else str(_hash)
            except Exception:
                hash_hex = str(_hash)
            return web.json_response({
                "success": True,
                "data": {
                    "code": row[0],
                    "guild_id": str(row[1]),
                    "created_at": int(getattr(row[2], "timestamp", lambda: 0)()),
                    "includes": row[3],
                    "version": int(row[4]),
                    "size_bytes": int(row[5]),
                    "hash": hash_hex,
                }
            }, status=200)
        except Exception:
            logger.exception("IPC backup detail failed")
            return web.json_response({"success": False, "code": "detail_failed"}, status=500)

    async def _handle_backup_delete2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            code = (data.get("code") or "").strip()
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("SELECT guild_id FROM backups WHERE code=%s", (code,))
                row = await cur.fetchone()
                if not row or int(row[0]) != guild_id:
                    return web.json_response({"success": False, "code": "not_found"}, status=404)
                await cur.execute("DELETE FROM backups WHERE code=%s", (code,))
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC backup delete failed")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    async def _handle_backup_restore2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            code = (data.get("code") or "").strip()
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            cog = self.bot.get_cog("BackupCog")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            # Strikte Guild-Isolation: prüfe, dass der Code zu dieser Guild gehört
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("SELECT guild_id FROM backups WHERE code=%s", (code,))
                row = await cur.fetchone()
            if not row or int(row[0]) != guild_id:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            # Backup laden (zusätzliche Validierung im Cog)
            await cog._fetch_backup(code, guild_id=guild_id)
            job_id = await cog._queue_job(guild_id, "restore", code)
            job_row = await cog._fetch_job(job_id)
            asyncio.create_task(cog._run_job(job_row))
            return web.json_response({"success": True, "job_id": int(job_id)}, status=200)
        except Exception:
            logger.exception("IPC backup restore failed")
            return web.json_response({"success": False, "code": "restore_failed"}, status=500)

    async def _handle_backup_status2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            cog = self.bot.get_cog("BackupCog")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            job = await cog._fetch_last_job_for_guild(guild_id)
            if not job:
                return web.json_response({"success": True, "job": None}, status=200)
            out = {
                "job_id": int(job.get("job_id")),
                "type": job.get("type"),
                "status": job.get("status"),
                "step": int(job.get("step") or 0),
                "total_steps": int(job.get("total_steps") or 0),
                "last_error": job.get("last_error"),
                "created_at": int(getattr(job.get("created_at"), "timestamp", lambda: 0)()),
            }
            return web.json_response({"success": True, "job": out}, status=200)
        except Exception:
            logger.exception("IPC backup status failed")
            return web.json_response({"success": False, "code": "status_failed"}, status=500)


    async def _handle_backup_export2(self, request: web.Request) -> web.Response:
        """Exportiert ein Backup als Bytes (Base64) über IPC.

        Request JSON: { guild_id:int, code:str, fmt:str in {"zst","gz","json"} }
        Response (200): { success:true, filename:str, data_b64:str }
        Fehler: 401 unauthorized, 404 not_found, 503 cog_unavailable, 500 export_failed
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            code = (data.get("code") or "").strip()
            fmt = (data.get("fmt") or "zst").strip().lower()

            # Gültige Guild + Code-Zugehörigkeit prüfen
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            cog = self.bot.get_cog("BackupCog")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)

            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("SELECT guild_id FROM backups WHERE code=%s", (code,))
                row = await cur.fetchone()
            if not row or int(row[0]) != guild_id:
                return web.json_response({"success": False, "code": "not_found"}, status=404)

            filename, raw_bytes = await cog._export_backup_bytes(code, fmt=fmt)

            # Base64 für sicheren Transport über JSON
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return web.json_response({"success": True, "filename": filename, "data_b64": b64}, status=200)
        except Exception:
            logger.exception("IPC backup export failed")
            return web.json_response({"success": False, "code": "export_failed"}, status=500)

    async def _handle_backup_import2(self, request: web.Request) -> web.Response:
        """Importiert ein Backup vom Client (Base64‑Bytes) in die DB.

        Request JSON: { guild_id:int, overwrite:bool, file_b64:str }
        Response (200): { success:true, code:str }
        Fehler: 401 unauthorized, 400 invalid_payload, 404 guild_not_found, 503 cog_unavailable, 500 import_failed
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            file_b64 = data.get("file_b64")
            overwrite = bool(data.get("overwrite", False))

            if guild_id_raw is None or not isinstance(file_b64, str) or len(file_b64) == 0:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            guild_id = int(guild_id_raw)

            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            cog = self.bot.get_cog("BackupCog")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)

            # Eingangsgrößen prüfen: Base64 Länge limitiert (~66% Overhead einkalkuliert)
            if len(file_b64) > 70 * 1024 * 1024:  # ~70 MiB Base64-String
                return web.json_response({"success": False, "code": "file_too_large"}, status=413)
            try:
                raw = base64.b64decode(file_b64, validate=True)
            except Exception:
                return web.json_response({"success": False, "code": "invalid_base64"}, status=400)

            # Harte Größenbegrenzung für komprimierte Daten (50 MiB)
            if len(raw) > 50 * 1024 * 1024:
                return web.json_response({"success": False, "code": "file_too_large"}, status=413)

            # Import übernimmt Streaming‑Decompression & JSON‑Limits
            code = await cog._import_backup_bytes(raw, guild_id=guild_id, overwrite=overwrite)
            # Optional: DB-Eintrag prüfen/reparieren wie im Slash-Command
            try:
                await cog._verify_and_fix_db_entry(code)
            except Exception:
                # Kein Hard-Fail – weitergeben, aber loggen
                logger.warning("verify_and_fix_db_entry failed for code %s", code)

            return web.json_response({"success": True, "code": code}, status=200)
        except Exception:
            logger.exception("IPC backup import failed")
            return web.json_response({"success": False, "code": "import_failed"}, status=500)


    # (dead nested code removed - all handlers are class-level methods above)

    async def _handle_categories(self, request: web.Request) -> web.Response:
        """Liefert nur Kategorien (CategoryChannel) einer Guild."""
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            if guild_id_raw is None:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            guild_id = int(guild_id_raw)
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            out = []
            # Alle Kategorien (CategoryChannel) abrufen und nach Position sortieren
            categories = sorted(getattr(g, "categories", []) or [], key=lambda c: getattr(c, "position", 0))
            for cat in categories:
                out.append({
                    "id": str(getattr(cat, "id", 0)),
                    "name": getattr(cat, "name", str(getattr(cat, "id", "unknown"))),
                    "position": int(getattr(cat, "position", 0)),
                })
            return web.json_response({"success": True, "categories": out}, status=200)
        except Exception:
            logger.exception("IPC categories handler error")
            return web.json_response({"success": False, "code": "categories_failed"}, status=500)

    async def _handle_emojis(self, request: web.Request) -> web.Response:
        """Liefert Custom‑Emojis einer Guild. Fallback: fetch_emojis() bei leerem Cache.

        Request JSON: { "guild_id": 1234567890 }

        Response JSON (200): { "success": true, "server_emojis": [ { id, name, animated, url } ] }
        Fehler: 401 unauthorized, 404 guild_not_found, 502 fetch_failed:*, 504 timeout
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            if guild_id_raw is None:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            guild_id = int(guild_id_raw)
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            def _serialize(seq):
                out = []
                for e in seq or []:
                    try:
                        eid = int(getattr(e, "id", 0))
                        if not eid:
                            continue
                        animated = bool(getattr(e, "animated", False))
                        ext = "gif" if animated else "png"
                        url = f"https://cdn.discordapp.com/emojis/{eid}.{ext}?v=1"
                        out.append({
                            "id": str(eid),
                            "name": getattr(e, "name", None),
                            "animated": animated,
                            "url": url,
                        })
                    except Exception:
                        continue
                return out

            # Erst Cache verwenden
            server_emojis = _serialize(getattr(g, "emojis", []) or [])

            # Falls leer, on-demand nachladen
            if not server_emojis:
                try:
                    # optionaler Timeout aus Env
                    try:
                        timeout_val = float(os.getenv("ASTRA_EMOJI_FETCH_TIMEOUT", "10"))
                    except Exception:
                        timeout_val = 10.0

                    async def _fetch():
                        return await g.fetch_emojis()

                    emojis = await asyncio.wait_for(_fetch(), timeout=timeout_val)
                    server_emojis = _serialize(emojis)
                except asyncio.TimeoutError:
                    logger.warning("IPC emojis fetch timed out for guild %s", guild_id)
                    return web.json_response({"success": False, "code": "timeout"}, status=504)
                except Exception as e:
                    logger.warning("IPC emojis fetch failed for guild %s: %s", guild_id, type(e).__name__)
                    return web.json_response({"success": False, "code": f"fetch_failed:{type(e).__name__}"}, status=502)

            return web.json_response({"success": True, "server_emojis": server_emojis}, status=200)
        except Exception:
            logger.exception("IPC emojis handler error")
            return web.json_response({"success": False, "code": "emojis_failed"}, status=500)

    async def _handle_members_lookup(self, request: web.Request) -> web.Response:
        """Löst User-IDs in Profile auf (innerhalb des Bot-Prozesses)."""
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id_raw = data.get("guild_id")
            target_ids = data.get("user_ids")
            if guild_id_raw is None or not isinstance(target_ids, list):
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            guild_id = int(guild_id_raw)
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)

            # Limitierung auf 50 IDs
            target_ids = target_ids[:50]

            results = {}
            for uid_raw in target_ids:
                try:
                    uid = int(uid_raw)
                    member = g.get_member(uid)

                    logger.info(
                        "Member lookup: guild=%s user=%s cache_hit=%s",
                        guild_id, uid, member is not None
                    )

                    if member is None:
                        try:
                            member = await g.fetch_member(uid)
                            logger.info("Member lookup erfolgreich: user=%s", uid)

                        except discord.NotFound:
                            logger.warning(
                                "Discord NotFound: guild=%s user=%s",
                                guild_id, uid
                            )
                            continue
                        except discord.Forbidden:
                            logger.warning(
                                "Keine Berechtigung zum Abrufen von Mitglied %s auf Guild %s",
                                uid, guild_id
                            )
                            continue
                        except discord.HTTPException as e:
                            logger.warning(
                                "Discord-API-Fehler beim Abruf von Mitglied %s auf Guild %s: %s",
                                uid, guild_id, e
                            )
                            continue

                    results[str(uid)] = {
                        "id": str(member.id),
                        "username": member.name,
                        "display_name": member.display_name,
                        "avatar": str(member.display_avatar.url if member.display_avatar else ""),
                    }

                except (ValueError, TypeError):
                    continue

            return web.json_response({"success": True, "members": results}, status=200)
        except Exception:
            logger.exception("IPC members lookup handler error")
            return web.json_response({"success": False, "code": "lookup_failed"}, status=500)

    async def _handle_user_profile(self, request: web.Request) -> web.Response:
        """Ermittelt ein globales Discord-Benutzerprofil anhand einer User-ID.
        Verwendet den vorhandenen Bot-Client, versucht zuerst den lokalen Cache,
        fällt ansonsten auf fetch_user() zurück. Gibt einheitliche Felder zurück.
        """
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            user_id_raw = data.get("user_id")
            if user_id_raw is None:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            try:
                uid = int(user_id_raw)
                if uid <= 0:
                    raise ValueError
            except Exception:
                return web.json_response({"success": False, "code": "invalid_user_id"}, status=400)

            # Bot-Client vorhanden?
            bot = self.bot
            if bot is None or not getattr(bot, "user", None):
                return web.json_response({"success": False, "code": "client_unavailable"}, status=503)

            # Zuerst Cache
            user: discord.User | discord.Member | None = bot.get_user(uid)
            cache_hit = user is not None
            if user is None:
                # Timeout aus Env konfigurierbar
                try:
                    timeout_val = float(os.getenv("ASTRA_USER_FETCH_TIMEOUT", "6"))
                except Exception:
                    timeout_val = 6.0

                try:
                    async def _fetch():
                        return await bot.fetch_user(uid)

                    user = await asyncio.wait_for(_fetch(), timeout=timeout_val)
                except asyncio.TimeoutError:
                    logger.warning("IPC user_profile fetch timed out for user %s", uid)
                    return web.json_response({"success": False, "code": "timeout"}, status=504)
                except discord.NotFound:
                    return web.json_response({"success": False, "code": "user_not_found"}, status=404)
                except discord.Forbidden:
                    # Sollte bei fetch_user selten passieren, aber sicherheitshalber
                    return web.json_response({"success": False, "code": "forbidden"}, status=403)
                except discord.HTTPException as e:
                    logger.warning("IPC user_profile HTTP error for user %s: %s", uid, e)
                    return web.json_response({"success": False, "code": "upstream_error"}, status=502)
                except Exception:
                    logger.exception("IPC user_profile unexpected failure for user %s", uid)
                    return web.json_response({"success": False, "code": "fetch_failed"}, status=500)

            try:
                avatar_url = str(user.display_avatar.url) if getattr(user, "display_avatar", None) else ""
            except Exception:
                avatar_url = ""

            profile = {
                "user_id": str(user.id),
                "username": getattr(user, "name", None) or "",
                "global_name": getattr(user, "global_name", None),
                "display_name": getattr(user, "global_name", None) or getattr(user, "name", ""),
                "avatar_url": avatar_url,
            }

            logger.info("IPC user_profile resolved user=%s cache_hit=%s", uid, cache_hit)
            return web.json_response({"success": True, "profile": profile}, status=200)
        except Exception:
            logger.exception("IPC user_profile handler error")
            return web.json_response({"success": False, "code": "profile_failed"}, status=500)

    # =============================
    #   Guild-spezifisches Profil
    # =============================

    def _validate_image_b64(self, image_b64: str, mime: str | None) -> Tuple[bool, bytes | None, str | None]:
        """Validiert und dekodiert base64-kodierte Bilddaten.
        Rückgabe: (ok, bytes|None, error|None)
        Zulässige Typen: image/png, image/jpeg, image/webp, image/gif
        Max. Größe: 8 MiB
        """
        if not isinstance(image_b64, str) or len(image_b64) == 0:
            return False, None, "invalid_image"
        try:
            raw = base64.b64decode(image_b64, validate=True)
        except Exception:
            return False, None, "invalid_base64"
        max_bytes = 8 * 1024 * 1024  # 8 MiB
        if len(raw) == 0 or len(raw) > max_bytes:
            return False, None, "image_too_large"
        if mime:
            mime = mime.lower().strip()
            allowed = {"image/png", "image/jpeg", "image/webp", "image/gif"}
            if mime not in allowed:
                return False, None, "unsupported_type"
        return True, raw, None

    async def _get_guild_and_me(self, guild_id: int) -> Tuple[discord.Guild | None, discord.Member | None, str | None]:
        g = self.bot.get_guild(guild_id)
        if g is None:
            # Bot kann Guild evtl. nicht fetchen, also Fehler signalisieren
            return None, None, "guild_not_found"
        try:
            me = g.me or await g.fetch_member(self.bot.user.id)  # type: ignore
        except Exception:
            return g, None, "bot_member_not_found"
        return g, me, None

    async def _handle_profile_nickname(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            action = (data.get("action") or "").strip().lower()
            nickname = data.get("nickname")
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        if not guild_id or action not in {"set", "reset"}:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        g, me, err = await self._get_guild_and_me(guild_id)
        if err == "guild_not_found":
            return web.json_response({"success": False, "applied": False, "error": "Guild not found"}, status=404)
        if err == "bot_member_not_found" or me is None:
            return web.json_response({"success": False, "applied": False, "error": "Bot member not found"}, status=503)

        if action == "reset":
            nickname = None
        else:
            if nickname is not None:
                if not isinstance(nickname, str):
                    return web.json_response({"success": False, "applied": False, "error": "Invalid nickname"}, status=400)
                nickname = nickname.strip()
                if len(nickname) == 0:
                    nickname = None
                elif len(nickname) > 32:
                    return web.json_response({"success": False, "applied": False, "error": "Nickname too long"}, status=400)

        try:
            await me.edit(nick=nickname)
            return web.json_response({"success": True, "applied": True, "error": None}, status=200)
        except discord.Forbidden:  # type: ignore
            return web.json_response({"success": True, "applied": False, "error": "Missing permissions"}, status=200)
        except discord.HTTPException as e:  # type: ignore
            return web.json_response({"success": True, "applied": False, "error": f"HTTP {getattr(e, 'status', 'error')}"}, status=200)
        except Exception:
            logger.exception("IPC nickname edit failed")
            return web.json_response({"success": True, "applied": False, "error": "Unknown error"}, status=200)

    async def _handle_profile_avatar(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        # Diagnose: direkt nach dem JSON-Parsing protokollieren (ohne Base64-Inhalte)
        try:
            img_len = len(data.get("image_b64", "") or "") if isinstance(data, dict) else 0
        except Exception:
            img_len = 0
        try:
            ctype = request.content_type
        except Exception:
            ctype = None
        try:
            gid_val = data.get("guild_id") if isinstance(data, dict) else None
            gid_type = type(gid_val).__name__ if gid_val is not None else None
            action_val = (data.get("action") if isinstance(data, dict) else None)
            keys_list = list(data.keys()) if isinstance(data, dict) else []
        except Exception:
            gid_type = None
            action_val = None
            keys_list = []
        logger.info(
            "IPC avatar recv: content_type=%s keys=%s guild_id_type=%s action=%s image_b64_len=%s",
            ctype, [k for k in keys_list if k != "image_b64"], gid_type, action_val, img_len,
        )
        try:
            guild_id = int(data.get("guild_id"))
            action = (data.get("action") or "").strip().lower()
            image_b64 = data.get("image_b64")
            mime = data.get("mime")
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        if not guild_id or action not in {"set", "reset"}:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        g, me, err = await self._get_guild_and_me(guild_id)
        if err == "guild_not_found":
            return web.json_response({"success": False, "applied": False, "error": "Guild not found"}, status=404)
        if err == "bot_member_not_found" or me is None:
            return web.json_response({"success": False, "applied": False, "error": "Bot member not found"}, status=503)

        img_bytes: bytes | None = None
        if action == "set":
            ok, raw, img_err = self._validate_image_b64(image_b64, mime)
            if not ok or raw is None:
                return web.json_response({"success": False, "applied": False, "error": img_err or "invalid_image"}, status=400)
            img_bytes = raw
        else:
            img_bytes = None

        # Testmodus: Discord-Requests vollständig unterdrücken
        try:
            test_flag = str(os.getenv("ASTRA_TEST_NO_DISCORD", "")).strip().lower() in {"1", "true", "yes", "on"}
        except Exception:
            test_flag = False
        if test_flag:
            logger.info("[TEST] Suppress Discord member avatar edit for guild %s (test mode)", guild_id)
            return web.json_response({"success": True, "applied": False, "error": "Testmodus: Discord-Update unterdrückt"}, status=200)

        try:
            await me.edit(avatar=img_bytes)
            return web.json_response({"success": True, "applied": True, "error": None}, status=200)
        except TypeError:
            # discord.py Version unterstützt avatar ggf. nicht
            return web.json_response({"success": True, "applied": False, "error": "Unsupported discord.py for member avatar"}, status=200)
        except discord.Forbidden:  # type: ignore
            return web.json_response({"success": True, "applied": False, "error": "Missing permissions"}, status=200)
        except discord.HTTPException as e:  # type: ignore
            # Erweiterte Fehlerdiagnose: Status, Code und Text von Discord zurückgeben und protokollieren
            status_val = getattr(e, "status", None)
            code_val = getattr(e, "code", None)
            text_val = getattr(e, "text", None)
            logger.warning(
                "IPC avatar discord error: guild=%s action=%s http_status=%s code=%s text=%s",
                guild_id, "avatar", status_val, code_val, text_val,
            )
            return web.json_response({
                "success": True,
                "applied": False,
                "error": f"Discord error (status={status_val}, code={code_val}): {text_val}"
            }, status=200)
        except Exception:
            logger.exception("IPC avatar edit failed")
            return web.json_response({"success": True, "applied": False, "error": "Unknown error"}, status=200)

    async def _handle_profile_banner(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        # Diagnose: direkt nach dem JSON-Parsing protokollieren (ohne Base64-Inhalte)
        try:
            img_len = len(data.get("image_b64", "") or "") if isinstance(data, dict) else 0
        except Exception:
            img_len = 0
        try:
            ctype = request.content_type
        except Exception:
            ctype = None
        try:
            gid_val = data.get("guild_id") if isinstance(data, dict) else None
            gid_type = type(gid_val).__name__ if gid_val is not None else None
            action_val = (data.get("action") if isinstance(data, dict) else None)
            keys_list = list(data.keys()) if isinstance(data, dict) else []
        except Exception:
            gid_type = None
            action_val = None
            keys_list = []
        logger.info(
            "IPC banner recv: content_type=%s keys=%s guild_id_type=%s action=%s image_b64_len=%s",
            ctype, [k for k in keys_list if k != "image_b64"], gid_type, action_val, img_len,
        )
        try:
            guild_id = int(data.get("guild_id"))
            action = (data.get("action") or "").strip().lower()
            image_b64 = data.get("image_b64")
            mime = data.get("mime")
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        if not guild_id or action not in {"set", "reset"}:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

        g, me, err = await self._get_guild_and_me(guild_id)
        if err == "guild_not_found":
            return web.json_response({"success": False, "applied": False, "error": "Guild not found"}, status=404)
        if err == "bot_member_not_found" or me is None:
            return web.json_response({"success": False, "applied": False, "error": "Bot member not found"}, status=503)

        banner_bytes: bytes | None = None
        if action == "set":
            ok, raw, img_err = self._validate_image_b64(image_b64, mime)
            if not ok or raw is None:
                return web.json_response({"success": False, "applied": False, "error": img_err or "invalid_image"}, status=400)
            banner_bytes = raw
        else:
            banner_bytes = None

        # Testmodus: Discord-Requests vollständig unterdrücken
        try:
            test_flag = str(os.getenv("ASTRA_TEST_NO_DISCORD", "")).strip().lower() in {"1", "true", "yes", "on"}
        except Exception:
            test_flag = False
        if test_flag:
            logger.info("[TEST] Suppress Discord member banner edit for guild %s (test mode)", guild_id)
            return web.json_response({"success": True, "applied": False, "error": "Testmodus: Discord-Update unterdrückt"}, status=200)

        try:
            await me.edit(banner=banner_bytes)
            return web.json_response({"success": True, "applied": True, "error": None}, status=200)
        except TypeError:
            return web.json_response({"success": True, "applied": False, "error": "Unsupported discord.py for member banner"}, status=200)
        except discord.Forbidden:  # type: ignore
            return web.json_response({"success": True, "applied": False, "error": "Missing permissions"}, status=200)
        except discord.HTTPException as e:  # type: ignore
            # Erweiterte Fehlerdiagnose: Status, Code und Text von Discord zurückgeben und protokollieren
            status_val = getattr(e, "status", None)
            code_val = getattr(e, "code", None)
            text_val = getattr(e, "text", None)
            logger.warning(
                "IPC banner discord error: guild=%s action=%s http_status=%s code=%s text=%s",
                guild_id, "banner", status_val, code_val, text_val,
            )
            return web.json_response({
                "success": True,
                "applied": False,
                "error": f"Discord error (status={status_val}, code={code_val}): {text_val}"
            }, status=200)
        except Exception:
            logger.exception("IPC banner edit failed")
            return web.json_response({"success": True, "applied": False, "error": "Unknown error"}, status=200)

