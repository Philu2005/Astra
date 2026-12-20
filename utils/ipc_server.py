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

from aiohttp import web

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
        return self.secret and request.headers.get("X-Astra-IPC-Key") == self.secret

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
            # Notifier (YouTube/Twitch)
            web.post("/ipc/notifier/subscribe", self._handle_notifier_subscribe),
            web.post("/ipc/notifier/unsubscribe", self._handle_notifier_unsubscribe),
            web.post("/ipc/notifier/list", self._handle_notifier_list),
            web.post("/ipc/notifier/enable", self._handle_notifier_enable),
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
        try:
            return {
                "goal_id": int(goal_row[0]),
                "guild_id": str(goal_row[1]),
                "started_at": int(goal_row[2] or 0),
                "ends_at": int(goal_row[3] or 0),
                "reward_role_id": str(goal_row[4]) if goal_row[4] else None,
                "reward_text": goal_row[5],
                "active": bool(goal_row[6]),
                "channel_id": str(goal_row[7]) if goal_row[7] else None,
                "message_id": str(goal_row[8]) if goal_row[8] else None,
                "conditions": [
                    {"type": c[0], "target": int(c[1] or 0), "progress": int(c[2] or 0)} for c in cond_rows
                ],
            }
        except Exception:
            return None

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
                    if include_finished:
                        await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s ORDER BY started_at DESC", (guild_id,))
                    else:
                        await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s AND active=TRUE ORDER BY started_at DESC", (guild_id,))
                    rows = await cur.fetchall() or []
                    out = []
                    for r in rows:
                        await cur.execute("SELECT type, target, progress FROM community_goal_conditions WHERE goal_id=%s", (int(r[0]),))
                        conds = await cur.fetchall() or []
                        item = await self._serialize_goal_v2(r, conds)
                        if item:
                            out.append(item)
            return web.json_response({"success": True, "goals": out}, status=200)
        except Exception:
            logger.exception("IPC goals list failed (v2)")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_goals_status2(self, request: web.Request) -> web.Response:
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
                    await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s AND active=TRUE ORDER BY started_at DESC LIMIT 1", (guild_id,))
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": True, "active_goal": None}, status=200)
                    goal_id = int(row[0])
                    await cur.execute("SELECT type, target, progress FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                    conds = await cur.fetchall() or []
            item = await self._serialize_goal_v2(row, conds)
            return web.json_response({"success": True, "active_goal": item}, status=200)
        except Exception:
            logger.exception("IPC goals status failed (v2)")
            return web.json_response({"success": False, "code": "status_failed"}, status=500)

    async def _handle_goals_create2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            ends_at = int(data.get("ends_at"))
            reward_role_id = data.get("reward_role_id")
            reward_role_id = int(reward_role_id) if reward_role_id is not None else None
            reward_text = (data.get("reward_text") or None)
            conditions = data.get("conditions") or []
            if not isinstance(conditions, list):
                raise ValueError()
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            ch = g.get_channel(channel_id)
            if ch is None:
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)
            valid_conds = []
            for c in conditions:
                t = (c.get("type") or "").strip()
                try:
                    target = int(c.get("target"))
                except Exception:
                    target = None
                if t and target and target > 0:
                    valid_conds.append((t, target))
            if not valid_conds:
                return web.json_response({"success": False, "code": "no_conditions"}, status=400)
            try:
                from cogs.goals import format_goal_embed
                embed = format_goal_embed([(t, v, 0) for t, v in valid_conds], reward_text, ends_at, 0, len(valid_conds), reward_role=(g.get_role(reward_role_id) if reward_role_id else None))
            except Exception:
                desc = "\n".join([f"- {t}: {v}" for t, v in valid_conds])
                embed = discord.Embed(title="🎯 Community Goal", description=desc)
            msg = await ch.send(embed=embed)
            from datetime import datetime, timezone
            now_ts = int(datetime.now(timezone.utc).timestamp())
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("UPDATE community_goals SET active=FALSE WHERE guild_id=%s", (guild_id,))
                    await cur.execute(
                        "INSERT INTO community_goals (guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id) VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s)",
                        (guild_id, now_ts, ends_at, reward_role_id, reward_text, channel_id, msg.id)
                    )
                    await cur.execute("SELECT LAST_INSERT_ID()")
                    goal_id = (await cur.fetchone())[0]
                    for t, v in valid_conds:
                        await cur.execute("INSERT INTO community_goal_conditions (goal_id, type, target, progress) VALUES (%s,%s,%s,0)", (goal_id, t, v))
                    await conn.commit()
            return web.json_response({"success": True, "goal_id": int(goal_id), "message_id": str(msg.id), "channel_id": str(channel_id)}, status=200)
        except Exception:
            logger.exception("IPC goals create failed (v2)")
            return web.json_response({"success": False, "code": "create_failed"}, status=500)

    async def _handle_goals_delete2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            goal_id = int(data.get("goal_id"))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT guild_id, channel_id, msg_id FROM community_goals WHERE id=%s", (goal_id,))
                    row = await cur.fetchone()
                    if not row or int(row[0]) != guild_id:
                        return web.json_response({"success": False, "code": "not_found"}, status=404)
                    channel_id = int(row[1] or 0)
                    msg_id = int(row[2] or 0)
                    await cur.execute("DELETE FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                    await cur.execute("DELETE FROM community_goals WHERE id=%s", (goal_id,))
                    await conn.commit()
            g = self.bot.get_guild(guild_id)
            if g and channel_id and msg_id:
                ch = g.get_channel(channel_id)
                try:
                    if ch:
                        m = await ch.fetch_message(msg_id)
                        await m.delete()
                except Exception:
                    pass
            return web.json_response({"success": True, "deleted": 1}, status=200)
        except Exception:
            logger.exception("IPC goals delete failed (v2)")
            return web.json_response({"success": False, "code": "delete_failed"}, status=500)

    async def _handle_goals_activate2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            goal_id = int(data.get("goal_id"))
            active = bool(data.get("active", True))
        except Exception:
            return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
        try:
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    if active:
                        await cur.execute("UPDATE community_goals SET active=FALSE WHERE guild_id=%s", (guild_id,))
                    await cur.execute("UPDATE community_goals SET active=%s WHERE id=%s AND guild_id=%s", (True if active else False, goal_id, guild_id))
                    await conn.commit()
            return web.json_response({"success": True, "active": bool(active)}, status=200)
        except Exception:
            logger.exception("IPC goals activate failed (v2)")
            return web.json_response({"success": False, "code": "activate_failed"}, status=500)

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
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            platform = str(data.get("platform") or "").lower()
            channel_id = int(data.get("channel_id"))
            content_id = (data.get("content_id") or "").strip()
            ping_role_id = data.get("ping_role_id")
            ping_role_id = int(ping_role_id) if ping_role_id is not None else None
            if platform not in {"youtube", "twitch"} or not content_id:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            cog = self.bot.get_cog("Notifier")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            # YouTube: Kanal-ID ggf. auflösen
            if platform == "youtube":
                try:
                    yt_id = await cog._resolve_youtube_channel_id(content_id)
                    content_id = yt_id or content_id
                except Exception:
                    pass
            await cog.subscribe(guild_id, platform, channel_id, content_id, ping_role_id)
            await cog.set_enabled(guild_id, platform, True)
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC notifier subscribe failed")
            return web.json_response({"success": False, "code": "subscribe_failed"}, status=500)

    async def _handle_notifier_unsubscribe(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            platform = str(data.get("platform") or "").lower()
            channel_id = int(data.get("channel_id"))
            content_id = (data.get("content_id") or "").strip()
            if platform not in {"youtube", "twitch"} or not content_id:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            cog = self.bot.get_cog("Notifier")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            deleted = await cog.delete_subscription(guild_id, platform, channel_id, content_id)
            return web.json_response({"success": True, "deleted": int(deleted)}, status=200)
        except Exception:
            logger.exception("IPC notifier unsubscribe failed")
            return web.json_response({"success": False, "code": "unsubscribe_failed"}, status=500)

    async def _handle_notifier_list(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT discord_channel_id, platform, content_id, ping_role_id, last_item_id, last_sent_at FROM subscriptions WHERE guild_id=%s",
                    (str(guild_id),),
                )
                rows = await cur.fetchall()
            out = []
            for row in rows:
                ch_id, platform, content_id, ping_role_id, last_item_id, last_sent_at = row
                out.append({
                    "channel_id": str(ch_id),
                    "platform": platform,
                    "content_id": content_id,
                    "ping_role_id": str(ping_role_id) if ping_role_id else None,
                    "last_item_id": last_item_id,
                    "last_sent_at": int(getattr(last_sent_at, "timestamp", lambda: 0)()) if last_sent_at else None,
                })
            return web.json_response({"success": True, "subscriptions": out}, status=200)
        except Exception:
            logger.exception("IPC notifier list failed")
            return web.json_response({"success": False, "code": "list_failed"}, status=500)

    async def _handle_notifier_enable(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            platform = str(data.get("platform") or "").lower()
            enabled = bool(data.get("enabled", True))
            if platform not in {"youtube", "twitch"}:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            cog = self.bot.get_cog("Notifier")
            if cog is None:
                return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
            await cog.set_enabled(guild_id, platform, enabled)
            return web.json_response({"success": True}, status=200)
        except Exception:
            logger.exception("IPC notifier enable failed")
            return web.json_response({"success": False, "code": "enable_failed"}, status=500)

    # ------ Giveaways: class-level handlers (v2) ------

    async def _handle_gw_create2(self, request: web.Request) -> web.Response:
        if not self._auth(request):
            return web.json_response({"success": False, "code": "unauthorized"}, status=401)
        data = await self._json(request)
        try:
            guild_id = int(data.get("guild_id"))
            channel_id = int(data.get("channel_id"))
            prize = (data.get("prize") or "").strip()
            winners = int(data.get("winners") or 1)
            duration_seconds = int(data.get("duration_seconds") or 0)
            ends_at_ts = int(data.get("ends_at") or 0)
            role_name = (data.get("role_name") or None)
            level_req = data.get("level")
            level_req = int(level_req) if level_req is not None else None
            messages_required = data.get("messages_required")
            messages_required = int(messages_required) if messages_required is not None else None
            if not guild_id or not channel_id or not prize:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

            from cogs.giveaway import GiveawayButton, gwtimes

            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            ch = g.get_channel(channel_id)
            if ch is None:
                return web.json_response({"success": False, "code": "channel_not_found"}, status=404)

            from datetime import datetime, timedelta, timezone
            now = datetime.now(timezone.utc)
            if ends_at_ts > 0:
                end_dt = datetime.fromtimestamp(ends_at_ts, tz=timezone.utc)
            elif duration_seconds > 0:
                end_dt = now + timedelta(seconds=duration_seconds)
            else:
                return web.json_response({"success": False, "code": "invalid_time"}, status=400)

            embed = discord.Embed(title="🎉 Gewinnspiel", description=f"Preis: **{prize}**")
            embed.add_field(name="Gewinner", value=str(winners))
            embed.add_field(name="Endet", value=discord.utils.format_dt(end_dt, style='R'))
            view = GiveawayButton(self.bot)
            msg = await ch.send("🎉 **Neues Gewinnspiel** 🎉", embed=embed, view=view)

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO giveaway_active (guildID, creatorID, channelID, entrys, messageID, prize, winners, time, role, level, messages_required, ended, role_name) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s)",
                        (
                            g.id,
                            getattr(self.bot.user, "id", 0),
                            ch.id,
                            0,
                            msg.id,
                            prize,
                            winners,
                            int(end_dt.timestamp()),
                            None,
                            level_req,
                            messages_required,
                            role_name,
                        ),
                    )

            self.bot.loop.create_task(gwtimes(self.bot, end_dt, msg.id))

            return web.json_response({"success": True, "message_id": str(msg.id), "channel_id": str(ch.id), "ends_at": int(end_dt.timestamp())}, status=200)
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
            g = self.bot.get_guild(guild_id)
            if g is None:
                return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("UPDATE giveaway_active SET ended=1 WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
            for ch in g.text_channels:
                try:
                    msg = await ch.fetch_message(message_id)
                    if msg:
                        try:
                            await msg.edit(content="`❌` Giveaway Ended `❌`", view=None)
                        except Exception:
                            pass
                        break
                except Exception:
                    continue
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
                    await cur.execute("UPDATE giveaway_active SET ended=1 WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
                    await cur.execute("DELETE FROM giveaway_entrys WHERE messageID=%s", (message_id,))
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
                    await cur.execute("SELECT winners, channelID FROM giveaway_active WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
                    row = await cur.fetchone()
                    if not row:
                        return web.json_response({"success": False, "code": "not_found"}, status=404)
                    winners, channel_id = int(row[0]), int(row[1])
                    await cur.execute("SELECT userID FROM giveaway_entrys WHERE messageID=%s", (message_id,))
                    users = [int(r[0]) for r in await cur.fetchall()]
            import random
            if not users:
                return web.json_response({"success": False, "code": "no_entries"}, status=400)
            chosen = random.sample(users, k=min(winners, len(users)))
            g = self.bot.get_guild(guild_id)
            ch = g.get_channel(channel_id) if g else None
            try:
                if ch:
                    mentions = " ".join(f"<@{uid}>" for uid in chosen)
                    await ch.send(f"🎉 Neue Gewinner (Reroll): {mentions}")
            except Exception:
                pass
            return web.json_response({"success": True, "winners": [str(u) for u in chosen]}, status=200)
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
                        await cur.execute("SELECT guildID, channelID, messageID, prize, winners, time, ended FROM giveaway_active WHERE guildID=%s ORDER BY time DESC", (guild_id,))
                    else:
                        await cur.execute("SELECT guildID, channelID, messageID, prize, winners, time, ended FROM giveaway_active WHERE guildID=%s AND ended=0 ORDER BY time ASC", (guild_id,))
                    rows = await cur.fetchall()
            data_out = [
                {
                    "guild_id": str(r[0]),
                    "channel_id": str(r[1]),
                    "message_id": str(r[2]),
                    "prize": r[3],
                    "winners": int(r[4]),
                    "ends_at": int(r[5]),
                    "ended": bool(int(r[6])),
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
                    "SELECT code, guild_id, created_at, includes, version, size_bytes FROM backups WHERE code=%s",
                    (code,),
                )
                row = await cur.fetchone()
            if not row or int(row[1]) != guild_id:
                return web.json_response({"success": False, "code": "not_found"}, status=404)
            return web.json_response({
                "success": True,
                "data": {
                    "code": row[0],
                    "guild_id": str(row[1]),
                    "created_at": int(getattr(row[2], "timestamp", lambda: 0)()),
                    "includes": row[3],
                    "version": int(row[4]),
                    "size_bytes": int(row[5]),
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
            await cog._fetch_backup(code)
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

        # =============================
        #          Giveaways
        # =============================

        async def _handle_gw_create(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                channel_id = int(data.get("channel_id"))
                prize = (data.get("prize") or "").strip()
                winners = int(data.get("winners") or 1)
                duration_seconds = int(data.get("duration_seconds") or 0)
                ends_at_ts = int(data.get("ends_at") or 0)
                role_name = (data.get("role_name") or None)
                level_req = data.get("level")
                level_req = int(level_req) if level_req is not None else None
                messages_required = data.get("messages_required")
                messages_required = int(messages_required) if messages_required is not None else None

                if not guild_id or not channel_id or not prize:
                    return web.json_response({"success": False, "code": "invalid_payload"}, status=400)

                from cogs.giveaway import GiveawayButton, gwtimes  # lokal importieren

                g = self.bot.get_guild(guild_id)
                if g is None:
                    return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
                ch = g.get_channel(channel_id)
                if ch is None:
                    return web.json_response({"success": False, "code": "channel_not_found"}, status=404)

                # Endzeit bestimmen
                from datetime import datetime, timedelta, timezone
                now = datetime.now(timezone.utc)
                if ends_at_ts > 0:
                    end_dt = datetime.fromtimestamp(ends_at_ts, tz=timezone.utc)
                elif duration_seconds > 0:
                    end_dt = now + timedelta(seconds=duration_seconds)
                else:
                    return web.json_response({"success": False, "code": "invalid_time"}, status=400)

                # Embed ähnlich zum Cog
                embed = discord.Embed(title="🎉 Gewinnspiel", description=f"Preis: **{prize}**")
                embed.add_field(name="Gewinner", value=str(winners))
                embed.add_field(name="Endet", value=discord.utils.format_dt(end_dt, style='R'))
                view = GiveawayButton(self.bot)
                msg = await ch.send("🎉 **Neues Gewinnspiel** 🎉", embed=embed, view=view)

                # DB eintragen
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "INSERT INTO giveaway_active (guildID, creatorID, channelID, entrys, messageID, prize, winners, time, role, level, messages_required, ended, role_name) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s)",
                            (
                                g.id,
                                getattr(self.bot.user, "id", 0),
                                ch.id,
                                0,
                                msg.id,
                                prize,
                                winners,
                                int(end_dt.timestamp()),
                                None,
                                level_req,
                                messages_required,
                                role_name,
                            ),
                        )

                # End‑Timer planen
                self.bot.loop.create_task(gwtimes(self.bot, end_dt, msg.id))

                return web.json_response({"success": True, "message_id": str(msg.id), "channel_id": str(ch.id), "ends_at": int(end_dt.timestamp())}, status=200)
            except Exception:
                logger.exception("IPC giveaway create failed")
                return web.json_response({"success": False, "code": "create_failed"}, status=500)

        async def _handle_gw_end(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                message_id = int(data.get("message_id"))
                g = self.bot.get_guild(guild_id)
                if g is None:
                    return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
                # Markiere in DB und versuche Nachricht zu editieren
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("UPDATE giveaway_active SET ended=1 WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
                # Nachricht updaten (best‑effort)
                for ch in g.text_channels:
                    try:
                        msg = await ch.fetch_message(message_id)
                        if msg:
                            try:
                                await msg.edit(content="`❌` Giveaway Ended `❌`", view=None)
                            except Exception:
                                pass
                            break
                    except Exception:
                        continue
                return web.json_response({"success": True}, status=200)
            except Exception:
                logger.exception("IPC giveaway end failed")
                return web.json_response({"success": False, "code": "end_failed"}, status=500)

        async def _handle_gw_cancel(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                message_id = int(data.get("message_id"))
                # DB: als beendet markieren und Einträge löschen
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("UPDATE giveaway_active SET ended=1 WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
                        await cur.execute("DELETE FROM giveaway_entrys WHERE messageID=%s", (message_id,))
                return web.json_response({"success": True}, status=200)
            except Exception:
                logger.exception("IPC giveaway cancel failed")
                return web.json_response({"success": False, "code": "cancel_failed"}, status=500)

        async def _handle_gw_reroll(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                message_id = int(data.get("message_id"))
                # Gewinner neu ziehen: hole Anzahl Gewinner und Teilnehmer
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT winners, channelID FROM giveaway_active WHERE messageID=%s AND guildID=%s", (message_id, guild_id))
                        row = await cur.fetchone()
                        if not row:
                            return web.json_response({"success": False, "code": "not_found"}, status=404)
                        winners, channel_id = int(row[0]), int(row[1])
                        await cur.execute("SELECT userID FROM giveaway_entrys WHERE messageID=%s", (message_id,))
                        users = [int(r[0]) for r in await cur.fetchall()]
                import random
                if not users:
                    return web.json_response({"success": False, "code": "no_entries"}, status=400)
                chosen = random.sample(users, k=min(winners, len(users)))
                # Best‑effort Ankündigung im Kanal
                g = self.bot.get_guild(guild_id)
                ch = g.get_channel(channel_id) if g else None
                try:
                    if ch:
                        mentions = " ".join(f"<@{uid}>" for uid in chosen)
                        await ch.send(f"🎉 Neue Gewinner (Reroll): {mentions}")
                except Exception:
                    pass
                return web.json_response({"success": True, "winners": [str(u) for u in chosen]}, status=200)
            except Exception:
                logger.exception("IPC giveaway reroll failed")
                return web.json_response({"success": False, "code": "reroll_failed"}, status=500)

        async def _handle_gw_list(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                include_ended = bool(data.get("include_ended", False))
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        if include_ended:
                            await cur.execute("SELECT guildID, channelID, messageID, prize, winners, time, ended FROM giveaway_active WHERE guildID=%s ORDER BY time DESC", (guild_id,))
                        else:
                            await cur.execute("SELECT guildID, channelID, messageID, prize, winners, time, ended FROM giveaway_active WHERE guildID=%s AND ended=0 ORDER BY time ASC", (guild_id,))
                        rows = await cur.fetchall()
                data_out = [
                    {
                        "guild_id": str(r[0]),
                        "channel_id": str(r[1]),
                        "message_id": str(r[2]),
                        "prize": r[3],
                        "winners": int(r[4]),
                        "ends_at": int(r[5]),
                        "ended": bool(int(r[6])),
                    } for r in rows
                ]
                return web.json_response({"success": True, "giveaways": data_out}, status=200)
            except Exception:
                logger.exception("IPC giveaway list failed")
                return web.json_response({"success": False, "code": "list_failed"}, status=500)

        # =============================
        #            Backups
        # =============================

        async def _handle_backup_create(self, request: web.Request) -> web.Response:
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

        async def _handle_backup_list(self, request: web.Request) -> web.Response:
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

        async def _handle_backup_detail(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                code = (data.get("code") or "").strip()
                async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "SELECT code, guild_id, created_at, includes, version, size_bytes FROM backups WHERE code=%s",
                        (code,),
                    )
                    row = await cur.fetchone()
                if not row or int(row[1]) != guild_id:
                    return web.json_response({"success": False, "code": "not_found"}, status=404)
                return web.json_response({
                    "success": True,
                    "data": {
                        "code": row[0],
                        "guild_id": str(row[1]),
                        "created_at": int(getattr(row[2], "timestamp", lambda: 0)()),
                        "includes": row[3],
                        "version": int(row[4]),
                        "size_bytes": int(row[5]),
                    }
                }, status=200)
            except Exception:
                logger.exception("IPC backup detail failed")
                return web.json_response({"success": False, "code": "detail_failed"}, status=500)

        async def _handle_backup_delete(self, request: web.Request) -> web.Response:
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

        async def _handle_backup_restore(self, request: web.Request) -> web.Response:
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
                # Validieren, dass Code existiert
                await cog._fetch_backup(code)
                # Job anlegen (ohne Status‑Nachricht, da API‑seitig)
                job_id = await cog._queue_job(guild_id, "restore", code)
                # Worker verarbeitet pending jobs automatisch; sicherheitshalber kurz anstoßen
                job_row = await cog._fetch_job(job_id)
                asyncio.create_task(cog._run_job(job_row))
                return web.json_response({"success": True, "job_id": int(job_id)}, status=200)
            except Exception:
                logger.exception("IPC backup restore failed")
                return web.json_response({"success": False, "code": "restore_failed"}, status=500)

        async def _handle_backup_status(self, request: web.Request) -> web.Response:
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
                # serialize minimal job info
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

        # =============================
        #           Notifier
        # =============================

        async def _handle_notifier_subscribe(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                platform = str(data.get("platform") or "").lower()
                channel_id = int(data.get("channel_id"))
                content_id = (data.get("content_id") or "").strip()
                ping_role_id = data.get("ping_role_id")
                ping_role_id = int(ping_role_id) if ping_role_id is not None else None
                if platform not in {"youtube", "twitch"} or not content_id:
                    return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
                cog = self.bot.get_cog("Notifier")
                if cog is None:
                    return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
                # YouTube: Kanal-ID ggf. auflösen
                if platform == "youtube":
                    try:
                        yt_id = await cog._resolve_youtube_channel_id(content_id)
                        content_id = yt_id or content_id
                    except Exception:
                        # Fallback: nutze Eingabe als content_id
                        pass
                await cog.subscribe(guild_id, platform, channel_id, content_id, ping_role_id)
                await cog.set_enabled(guild_id, platform, True)
                return web.json_response({"success": True}, status=200)
            except Exception:
                logger.exception("IPC notifier subscribe failed")
                return web.json_response({"success": False, "code": "subscribe_failed"}, status=500)

        async def _handle_notifier_unsubscribe(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                platform = str(data.get("platform") or "").lower()
                channel_id = int(data.get("channel_id"))
                content_id = (data.get("content_id") or "").strip()
                if platform not in {"youtube", "twitch"} or not content_id:
                    return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
                cog = self.bot.get_cog("Notifier")
                if cog is None:
                    return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
                deleted = await cog.delete_subscription(guild_id, platform, channel_id, content_id)
                return web.json_response({"success": True, "deleted": int(deleted)}, status=200)
            except Exception:
                logger.exception("IPC notifier unsubscribe failed")
                return web.json_response({"success": False, "code": "unsubscribe_failed"}, status=500)

        async def _handle_notifier_list(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                async with self.bot.pool.acquire() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "SELECT discord_channel_id, platform, content_id, ping_role_id, last_item_id, last_sent_at FROM subscriptions WHERE guild_id=%s",
                        (str(guild_id),),
                    )
                    rows = await cur.fetchall()
                out = []
                for row in rows:
                    ch_id, platform, content_id, ping_role_id, last_item_id, last_sent_at = row
                    out.append({
                        "channel_id": str(ch_id),
                        "platform": platform,
                        "content_id": content_id,
                        "ping_role_id": str(ping_role_id) if ping_role_id else None,
                        "last_item_id": last_item_id,
                        "last_sent_at": int(getattr(last_sent_at, "timestamp", lambda: 0)()) if last_sent_at else None,
                    })
                return web.json_response({"success": True, "subscriptions": out}, status=200)
            except Exception:
                logger.exception("IPC notifier list failed")
                return web.json_response({"success": False, "code": "list_failed"}, status=500)

        async def _handle_notifier_enable(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                platform = str(data.get("platform") or "").lower()
                enabled = bool(data.get("enabled", True))
                if platform not in {"youtube", "twitch"}:
                    return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
                cog = self.bot.get_cog("Notifier")
                if cog is None:
                    return web.json_response({"success": False, "code": "cog_unavailable"}, status=503)
                await cog.set_enabled(guild_id, platform, enabled)
                return web.json_response({"success": True}, status=200)
            except Exception:
                logger.exception("IPC notifier enable failed")
                return web.json_response({"success": False, "code": "enable_failed"}, status=500)

        # =============================
        #        Temporary Voice
        # =============================

        async def _tv_resolve_visibility(self, joinhub: discord.VoiceChannel | None) -> str | None:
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

        async def _handle_tempvoice_get(self, request: web.Request) -> web.Response:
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
                visibility = await self._tv_resolve_visibility(joinhub) if isinstance(joinhub, discord.VoiceChannel) else None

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
                logger.exception("IPC tempvoice get failed")
                return web.json_response({"success": False, "code": "get_failed"}, status=500)

        async def _handle_tempvoice_set(self, request: web.Request) -> web.Response:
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

                # Overwrites bestimmen (analog zum Cog)
                ovw: dict[discord.abc.Snowflake, discord.PermissionOverwrite]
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
                else:  # rolle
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
                logger.exception("IPC tempvoice set failed")
                return web.json_response({"success": False, "code": "set_failed"}, status=500)

        async def _handle_tempvoice_disable(self, request: web.Request) -> web.Response:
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
                logger.exception("IPC tempvoice disable failed")
                return web.json_response({"success": False, "code": "disable_failed"}, status=500)

        # =============================
        #           AutoReact
        # =============================

        async def _handle_autoreact_list(self, request: web.Request) -> web.Response:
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
                logger.exception("IPC autoreact list failed")
                return web.json_response({"success": False, "code": "list_failed"}, status=500)

        async def _handle_autoreact_set(self, request: web.Request) -> web.Response:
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
                        # Upsert: Lösche evtl. Altregel, füge neue ein
                        await cur.execute("DELETE FROM autoreact WHERE guildID=%s AND channelID=%s", (guild_id, channel_id))
                        await cur.execute("INSERT INTO autoreact (guildID, channelID, emoji) VALUES (%s,%s,%s)", (guild_id, channel_id, emoji))
                return web.json_response({"success": True}, status=200)
            except Exception:
                logger.exception("IPC autoreact set failed")
                return web.json_response({"success": False, "code": "set_failed"}, status=500)

        async def _handle_autoreact_delete(self, request: web.Request) -> web.Response:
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
                logger.exception("IPC autoreact delete failed")
                return web.json_response({"success": False, "code": "delete_failed"}, status=500)

        # =============================
        #       Community Goals
        # =============================

        async def _serialize_goal(self, goal_row, cond_rows):
            try:
                return {
                    "goal_id": int(goal_row[0]),
                    "guild_id": str(goal_row[1]),
                    "started_at": int(goal_row[2] or 0),
                    "ends_at": int(goal_row[3] or 0),
                    "reward_role_id": str(goal_row[4]) if goal_row[4] else None,
                    "reward_text": goal_row[5],
                    "active": bool(goal_row[6]),
                    "channel_id": str(goal_row[7]) if goal_row[7] else None,
                    "message_id": str(goal_row[8]) if goal_row[8] else None,
                    "conditions": [
                        {"type": c[0], "target": int(c[1] or 0), "progress": int(c[2] or 0)} for c in cond_rows
                    ],
                }
            except Exception:
                return None

        async def _handle_goals_list(self, request: web.Request) -> web.Response:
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
                        if include_finished:
                            await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s ORDER BY started_at DESC", (guild_id,))
                        else:
                            await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s AND active=TRUE ORDER BY started_at DESC", (guild_id,))
                        rows = await cur.fetchall() or []
                        out = []
                        for r in rows:
                            await cur.execute("SELECT type, target, progress FROM community_goal_conditions WHERE goal_id=%s", (int(r[0]),))
                            conds = await cur.fetchall() or []
                            item = await self._serialize_goal(r, conds)
                            if item:
                                out.append(item)
                return web.json_response({"success": True, "goals": out}, status=200)
            except Exception:
                logger.exception("IPC goals list failed")
                return web.json_response({"success": False, "code": "list_failed"}, status=500)

        async def _handle_goals_status(self, request: web.Request) -> web.Response:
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
                        await cur.execute("SELECT id, guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id FROM community_goals WHERE guild_id=%s AND active=TRUE ORDER BY started_at DESC LIMIT 1", (guild_id,))
                        row = await cur.fetchone()
                        if not row:
                            return web.json_response({"success": True, "active_goal": None}, status=200)
                        goal_id = int(row[0])
                        await cur.execute("SELECT type, target, progress FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                        conds = await cur.fetchall() or []
                item = await self._serialize_goal(row, conds)
                return web.json_response({"success": True, "active_goal": item}, status=200)
            except Exception:
                logger.exception("IPC goals status failed")
                return web.json_response({"success": False, "code": "status_failed"}, status=500)

        async def _handle_goals_create(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                channel_id = int(data.get("channel_id"))
                ends_at = int(data.get("ends_at"))
                reward_role_id = data.get("reward_role_id")
                reward_role_id = int(reward_role_id) if reward_role_id is not None else None
                reward_text = (data.get("reward_text") or None)
                conditions = data.get("conditions") or []  # list of {type, target}
                assert isinstance(conditions, list)
            except Exception:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            try:
                g = self.bot.get_guild(guild_id)
                if g is None:
                    return web.json_response({"success": False, "code": "guild_not_found"}, status=404)
                ch = g.get_channel(channel_id)
                if ch is None:
                    return web.json_response({"success": False, "code": "channel_not_found"}, status=404)

                # Embed ähnlich zum Cog erzeugen
                valid_conds = []
                for c in conditions:
                    t = (c.get("type") or "").strip()
                    try:
                        target = int(c.get("target"))
                    except Exception:
                        target = None
                    if t and target and target > 0:
                        valid_conds.append((t, target))
                if not valid_conds:
                    return web.json_response({"success": False, "code": "no_conditions"}, status=400)

                try:
                    from cogs.goals import format_goal_embed
                    embed = format_goal_embed([(t, v, 0) for t, v in valid_conds], reward_text, ends_at, 0, len(valid_conds), reward_role=(g.get_role(reward_role_id) if reward_role_id else None))
                except Exception:
                    # Minimaler Fallback‑Embed
                    desc = "\n".join([f"- {t}: {v}" for t, v in valid_conds])
                    embed = discord.Embed(title="🎯 Community Goal", description=desc)
                msg = await ch.send(embed=embed)

                now_ts = int(asyncio.get_running_loop().time())
                # DB anlegen
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("UPDATE community_goals SET active=FALSE WHERE guild_id=%s", (guild_id,))
                        await cur.execute(
                            "INSERT INTO community_goals (guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id) VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s)",
                            (guild_id, now_ts, ends_at, reward_role_id, reward_text, channel_id, msg.id)
                        )
                        await cur.execute("SELECT LAST_INSERT_ID()")
                        goal_id = (await cur.fetchone())[0]
                        for t, v in valid_conds:
                            await cur.execute(
                                "INSERT INTO community_goal_conditions (goal_id, type, target, progress) VALUES (%s,%s,%s,0)",
                                (goal_id, t, v)
                            )
                        await conn.commit()
                return web.json_response({"success": True, "goal_id": int(goal_id), "message_id": str(msg.id), "channel_id": str(channel_id)}, status=200)
            except Exception:
                logger.exception("IPC goals create failed")
                return web.json_response({"success": False, "code": "create_failed"}, status=500)

        async def _handle_goals_delete(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                goal_id = int(data.get("goal_id"))
            except Exception:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            try:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        # Ownership prüfen
                        await cur.execute("SELECT guild_id, channel_id, msg_id FROM community_goals WHERE id=%s", (goal_id,))
                        row = await cur.fetchone()
                        if not row or int(row[0]) != guild_id:
                            return web.json_response({"success": False, "code": "not_found"}, status=404)
                        channel_id = int(row[1] or 0)
                        msg_id = int(row[2] or 0)
                        await cur.execute("DELETE FROM community_goal_conditions WHERE goal_id=%s", (goal_id,))
                        await cur.execute("DELETE FROM community_goals WHERE id=%s", (goal_id,))
                        await conn.commit()
                # Best‑effort Nachricht löschen
                g = self.bot.get_guild(guild_id)
                if g and channel_id and msg_id:
                    ch = g.get_channel(channel_id)
                    try:
                        if ch:
                            m = await ch.fetch_message(msg_id)
                            await m.delete()
                    except Exception:
                        pass
                return web.json_response({"success": True, "deleted": 1}, status=200)
            except Exception:
                logger.exception("IPC goals delete failed")
                return web.json_response({"success": False, "code": "delete_failed"}, status=500)

        async def _handle_goals_activate(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
                goal_id = int(data.get("goal_id"))
                active = bool(data.get("active", True))
            except Exception:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            try:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        if active:
                            await cur.execute("UPDATE community_goals SET active=FALSE WHERE guild_id=%s", (guild_id,))
                        await cur.execute("UPDATE community_goals SET active=%s WHERE id=%s AND guild_id=%s", (True if active else False, goal_id, guild_id))
                        await conn.commit()
                return web.json_response({"success": True, "active": bool(active)}, status=200)
            except Exception:
                logger.exception("IPC goals activate failed")
                return web.json_response({"success": False, "code": "activate_failed"}, status=500)

        # =============================
        #            Counting
        # =============================

        async def _handle_counting_get(self, request: web.Request) -> web.Response:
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
                logger.exception("IPC counting get failed")
                return web.json_response({"success": False, "code": "get_failed"}, status=500)

        async def _handle_counting_set(self, request: web.Request) -> web.Response:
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
                        await conn.commit()
                return web.json_response({"success": True, "channel_id": str(channel_id)}, status=200)
            except Exception:
                logger.exception("IPC counting set failed")
                return web.json_response({"success": False, "code": "set_failed"}, status=500)

        async def _handle_counting_disable(self, request: web.Request) -> web.Response:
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
                        await conn.commit()
                return web.json_response({"success": True, "disabled": bool(deleted > 0)}, status=200)
            except Exception:
                logger.exception("IPC counting disable failed")
                return web.json_response({"success": False, "code": "disable_failed"}, status=500)

        # =============================
        #              Tags
        # =============================

        async def _handle_tags_list(self, request: web.Request) -> web.Response:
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

        async def _handle_tags_get(self, request: web.Request) -> web.Response:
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

        async def _handle_tags_set(self, request: web.Request) -> web.Response:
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
                        # Upsert: falls vorhanden → Update, sonst Insert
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

        async def _handle_tags_delete(self, request: web.Request) -> web.Response:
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
        #            Birthday
        # =============================

        async def _birthday_defaults(self):
            return {
                "channel_id": None,
                "message_template": "Alles Gute zum Geburtstag, {mention}!",
                "send_hour": 9,
                "send_minute": 0,
                "tz_name": "Europe/Berlin",
                "use_embed": True,
                "enabled": True,
            }

        async def _handle_birthday_get(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
            except Exception:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            try:
                out = await self._birthday_defaults()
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

        async def _handle_birthday_set(self, request: web.Request) -> web.Response:
            if not self._auth(request):
                return web.json_response({"success": False, "code": "unauthorized"}, status=401)
            data = await self._json(request)
            try:
                guild_id = int(data.get("guild_id"))
            except Exception:
                return web.json_response({"success": False, "code": "invalid_payload"}, status=400)
            # Optional fields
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
                        # Ensure row exists with defaults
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

        async def _handle_birthday_enabled(self, request: web.Request) -> web.Response:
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
