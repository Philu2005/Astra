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
