# -*- coding: utf-8 -*-
import os
import io
import re
import html
import asyncio
import logging
import uuid
from typing import Optional, Literal, List, Tuple, Dict, Any
from discord import ui
import discord
from discord.ext import commands, tasks
from discord import app_commands
from utils.branding import get_current_colour

ASTRA_BLUE = discord.Colour.blue()

# =========================================================
#                      HELPERS
# =========================================================

# Globale Presets (passen für alle Felder)
# Values sind „Input-Strings“, die der Parser versteht.
GLOBAL_PRESETS = [
    ("Deaktiviert (0)", "0"),
    ("15 Minuten", "15m"),
    ("30 Minuten", "30m"),
    ("1 Stunde", "1h"),
    ("2 Stunden", "2h"),
    ("4 Stunden", "4h"),
    ("8 Stunden", "8h"),
    ("12 Stunden", "12h"),
    ("1 Tag", "1d"),
    ("2 Tage", "2d"),
    ("3 Tage", "3d"),
    ("1 Woche", "1w"),
    ("2 Wochen", "2w"),
]

def _plural(n: int, s: str, p: str) -> str:
    return f"{n} {s if n == 1 else p}"

def format_native_value(key: str, native: int) -> str:
    """
    Macht aus einem gespeicherten NATIVEN Wert (h oder min) eine hübsche Anzeige
    mit der "größten sinnvollen" Einheit.
    """
    # In Sekunden normalisieren:
    if key.endswith("_hours"):
        seconds = native * 3600
    else:
        seconds = native * 60

    # Größte passende Einheit wählen (w>d>h>m> s)
    if seconds % (7 * 24 * 3600) == 0 and seconds >= 7 * 24 * 3600:
        w = seconds // (7 * 24 * 3600)
        return _plural(w, "Woche", "Wochen")
    if seconds % (24 * 3600) == 0 and seconds >= 24 * 3600:
        d = seconds // (24 * 3600)
        return _plural(d, "Tag", "Tage")
    if seconds % 3600 == 0 and seconds >= 3600:
        h = seconds // 3600
        return _plural(h, "Stunde", "Stunden")
    if seconds % 60 == 0 and seconds >= 60:
        m = seconds // 60
        return _plural(m, "Minute", "Minuten")
    return _plural(int(seconds), "Sekunde", "Sekunden")

def human_cfg(cfg: dict) -> str:
    """Schöne Zusammenfassung fürs Embed."""
    lines = []
    lines.append(f"<:Astra_locked:1141824745243942912> **Auto-Close:** {format_native_value('autoclose_hours', cfg['autoclose_hours'])}")
    lines.append(f"<:Astra_time:1141303932061233202> **Reminder:** {format_native_value('remind_minutes', cfg['remind_minutes'])}")
    lines.append(f"<:Astra_file1:1141303837181886494> **Reopen-Fenster:** {format_native_value('reopen_hours', cfg['reopen_hours'])}")
    lines.append(f"<:Astra_support:1141303923752325210> **Ping-Throttle:** {format_native_value('ping_throttle_minutes', cfg['ping_throttle_minutes'])}")
    return "\n".join(lines)

def parse_duration_to_native(key: str, value: str, unit_hint: Optional[str]) -> int:
    """
    Parse flexible Dauer-Strings in die NATIVE Einheit des Felds.
    Unterstützt Kombinationen:  '1w2d3h30m20s'
    Unterstützte Einheiten: s, m, h, d, w  (Sekunden, Minuten, Stunden, Tage, Wochen)
    Nativ:
      *_hours   -> Stunden (int, rundet mathematisch)
      *_minutes -> Minuten (int, rundet mathematisch)
    """
    raw = (value or "").strip().lower().replace(" ", "")
    native_is_hours = key.endswith("_hours")

    import re
    token_re = re.compile(r"(\d+)([smhdw])")
    seconds_total = 0

    # 1) kombinierte Tokens einsammeln
    tokens = token_re.findall(raw)
    if tokens:
        for num_s, unit in tokens:
            num = int(num_s)
            if unit == "s":
                seconds_total += num
            elif unit == "m":
                seconds_total += num * 60
            elif unit == "h":
                seconds_total += num * 3600
            elif unit == "d":
                seconds_total += num * 86400
            elif unit == "w":
                seconds_total += num * 604800
        # in Nativeinheit konvertieren
        if native_is_hours:
            return round(seconds_total / 3600)
        else:
            return round(seconds_total / 60)

    # 2) nackte Zahl -> Einheit aus Hint bzw. nativ
    if raw.isdigit():
        num = int(raw)
        if unit_hint in ("s", "sec", "secs"):
            seconds_total = num
        elif unit_hint in ("m", "min", "mins"):
            seconds_total = num * 60
        elif unit_hint in ("h", "hr", "hrs"):
            seconds_total = num * 3600
        elif unit_hint in ("d", "day", "days"):
            seconds_total = num * 86400
        elif unit_hint in ("w", "wk", "wks"):
            seconds_total = num * 604800
        else:
            # Default: native Einheit
            if native_is_hours:
                return num
            else:
                return num
        # mit Hint angegeben:
        if native_is_hours:
            return round(seconds_total / 3600)
        else:
            return round(seconds_total / 60)

    # 3) Fallback: einzelne Zahl mit Einheiten-Suffix (z. B. "120m", "2h")
    m = re.fullmatch(r"(\d+)([smhdw])", raw)
    if m:
        num = int(m.group(1))
        unit = m.group(2)
        if unit == "s":
            seconds_total = num
        elif unit == "m":
            seconds_total = num * 60
        elif unit == "h":
            seconds_total = num * 3600
        elif unit == "d":
            seconds_total = num * 86400
        elif unit == "w":
            seconds_total = num * 604800
        if native_is_hours:
            return round(seconds_total / 3600)
        else:
            return round(seconds_total / 60)

    raise ValueError("Ungültiges Dauerformat.")

def mk_embed(
    *,
    title: str,
    description: str = "",
    color: discord.Colour = ASTRA_BLUE,
    thumb: Optional[str] = None,
    footer: Optional[str] = None,
) -> discord.Embed:
    e = discord.Embed(title=title, description=description, colour=color)
    if thumb:
        e.set_thumbnail(url=thumb)
    if footer:
        e.set_footer(text=footer)
    return e

def fmt_user(u: discord.abc.User) -> str:
    return f"{u.name}#{u.discriminator}"

def sanitize_filename(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", name)[:60]

# =========================================================
#                    DB INIT / CONFIG
# =========================================================


DEFAULT_CFG = dict(autoclose_hours=0, remind_minutes=0, reopen_hours=24, ping_throttle_minutes=0)

async def get_guild_config(pool, guild_id: int) -> dict:
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT autoclose_hours, remind_minutes, reopen_hours, ping_throttle_minutes "
                "FROM ticket_config WHERE guildID=%s",
                (guild_id,)
            )
            row = await cur.fetchone()

            if not row:
                await cur.execute(
                    "INSERT INTO ticket_config (guildID, autoclose_hours, remind_minutes, reopen_hours, ping_throttle_minutes) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (guild_id, 0, 0, 24, 0)
                )
                return DEFAULT_CFG.copy()

    # 🔥 NULL absichern
    return {
        "autoclose_hours": row[0] or 0,
        "remind_minutes": row[1] or 0,
        "reopen_hours": row[2] or 0,
        "ping_throttle_minutes": row[3] or 0,
    }

async def set_guild_config(pool, guild_id: int, **kwargs):
    fields = []
    vals: List = []

    for k, v in kwargs.items():
        if k in DEFAULT_CFG:
            fields.append(f"{k}=%s")
            vals.append(int(v))

    if not fields:
        return

    async with pool.acquire() as conn:
        async with conn.cursor() as cur:

            # 🔥 Stelle sicher, dass Eintrag existiert
            await cur.execute(
                "INSERT IGNORE INTO ticket_config (guildID) VALUES (%s)",
                (guild_id,)
            )

            vals.append(guild_id)
            q = f"UPDATE ticket_config SET {', '.join(fields)} WHERE guildID=%s"
            await cur.execute(q, tuple(vals))


# =========================================================
#           API-gestützte Panel-Veröffentlichung
# =========================================================

# Bot-seitige Idempotenz/Parallelitäts-Guards
_api_publish_locks: dict[tuple[int, int], asyncio.Lock] = {}

def _get_publish_lock(guild_id: int, channel_id: int) -> asyncio.Lock:
    key = (int(guild_id), int(channel_id))
    lock = _api_publish_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _api_publish_locks[key] = lock
    return lock

async def api_publish_ticket_panel(
    bot: commands.Bot,
    *,
    guild_id: int,
    channel_id: int,
    category_id: int,
    role_id: int,
    title: str,
    description: str,
) -> dict:
    """Erstellt ein Ticket-Panel als Discord-Nachricht und speichert panelMsgID.

    Rückgabe: {"message_id": int, "channel_id": int}
    Raises bei Discord-/Berechtigungs-/Datenfehlern.
    """
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        raise RuntimeError("Guild not found or not available")

    chan = guild.get_channel(int(channel_id)) or await guild.fetch_channel(int(channel_id))
    if not isinstance(chan, discord.TextChannel):
        raise RuntimeError("Target channel is not a text channel")

    cat = guild.get_channel(int(category_id))
    if not isinstance(cat, discord.CategoryChannel):
        raise RuntimeError("Category not found")

    role = guild.get_role(int(role_id))
    if role is None:
        raise RuntimeError("Role not found")

    me = guild.me or (await guild.fetch_member(bot.user.id))  # type: ignore
    perms = chan.permissions_for(me)
    if not perms.send_messages:
        raise PermissionError("Missing permission: Send Messages")
    if not perms.embed_links:
        raise PermissionError("Missing permission: Embed Links")

    # Embed wie im Wizard
    panel = mk_embed(
        title=title,
        description=description,
        color=ASTRA_BLUE,
        thumb=guild.icon.url if guild.icon else None,
        footer="Klicke auf den Button, um ein Ticket zu erstellen!",
    )

    # Nachricht senden (mit TicketOpenView für die Interaktion) – geschützt gegen parallele Veröffentlichungen
    lock = _get_publish_lock(guild.id, chan.id)
    async with lock:
        msg = await chan.send(embed=panel, view=TicketOpenView(bot))

    # DB: Konfiguration sichern und panelMsgID speichern
    if getattr(bot, "pool", None) is None:
        raise RuntimeError("DB pool not available")

    panel_key = str(uuid.uuid4())

    async with bot.pool.acquire() as conn:  # type: ignore[attr-defined]
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO ticketsystem(guildID, channelID, thema, description, roleID, categoryID, panel_key)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) AS new
                ON DUPLICATE KEY UPDATE thema       = new.thema,
                                        description = new.description,
                                        roleID      = new.roleID,
                                        categoryID  = new.categoryID
                """,
                (guild.id, chan.id, title, description, role.id, cat.id, panel_key),
            )
            # panelMsgID aktualisieren
            try:
                await cur.execute(
                    "UPDATE ticketsystem SET panelMsgID=%s WHERE guildID=%s AND channelID=%s AND thema=%s",
                    (int(msg.id), guild.id, chan.id, title),
                )
            except Exception:
                logging.getLogger("astra.ticket").warning("panelMsgID update failed")

    return {"message_id": int(msg.id), "channel_id": int(chan.id), "panel_key": panel_key}


async def api_update_ticket_panel(
    bot: commands.Bot,
    *,
    guild_id: int,
    channel_id: int,
    message_id: int,
    title: Optional[str] = None,
    description: Optional[str] = None,
) -> dict:
    """Bearbeitet ein vorhandenes Panel-Embed/Komponenten. Rückgabe wie publish.
    Raises, wenn Nachricht nicht existiert.
    """
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        raise RuntimeError("Guild not found or not available")

    chan = guild.get_channel(int(channel_id)) or await guild.fetch_channel(int(channel_id))
    if not isinstance(chan, discord.TextChannel):
        raise RuntimeError("Target channel is not a text channel")

    try:
        msg = await chan.fetch_message(int(message_id))
    except discord.NotFound:
        raise FileNotFoundError("Panel message not found")

    # Altes Embed übernehmen und Felder ersetzen
    new_embed = None
    if msg.embeds:
        e = msg.embeds[0]
        new_embed = mk_embed(
            title=title or (e.title or "Ticket"),
            description=description or (e.description or ""),
            color=e.colour or ASTRA_BLUE,
            thumb=guild.icon.url if guild.icon else None,
            footer="Klicke auf den Button, um ein Ticket zu erstellen!",
        )
    else:
        new_embed = mk_embed(
            title=title or "Ticket",
            description=description or "",
            color=ASTRA_BLUE,
            thumb=guild.icon.url if guild.icon else None,
            footer="Klicke auf den Button, um ein Ticket zu erstellen!",
        )

    await msg.edit(embed=new_embed, view=TicketOpenView(bot))

    # DB synchronisieren
    if getattr(bot, "pool", None):
        try:
            async with bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    # Spalten dynamisch aktualisieren
                    sets = []
                    vals = []
                    if title is not None:
                        sets.append("thema=%s")
                        vals.append(title)
                    if description is not None:
                        sets.append("description=%s")
                        vals.append(description)

                    if sets:
                        vals.extend([int(guild_id), int(channel_id)])
                        q = f"UPDATE ticketsystem SET {', '.join(sets)} WHERE guildID=%s AND channelID=%s"
                        await cur.execute(q, tuple(vals))
        except Exception:
            logging.getLogger("astra.ticket").exception("Failed to update database for api_update_ticket_panel")

    return {"message_id": int(msg.id), "channel_id": int(chan.id)}


class PanelTextModal(discord.ui.Modal, title="Ticket-Panel Texte"):

    def __init__(self, view: "SetupWizardView"):
        super().__init__(timeout=180)
        self.view = view

        self.inp_title = discord.ui.TextInput(
            label="Panel-Titel",
            placeholder="z. B. Support, Bewerben …",
            max_length=100,
            required=True,
            default=view.panel_title or None
        )

        self.inp_desc = discord.ui.TextInput(
            label="Panel-Beschreibung",
            style=discord.TextStyle.paragraph,
            placeholder="Beschreibe kurz den Zweck des Tickets.",
            max_length=1024,
            required=True,
            default=view.panel_desc or None
        )

        self.add_item(self.inp_title)
        self.add_item(self.inp_desc)

    async def on_submit(self, interaction: discord.Interaction):
        self.view.panel_title = str(self.inp_title.value)
        self.view.panel_desc = str(self.inp_desc.value)

        self.view._build()
        await interaction.response.edit_message(view=self.view)

# =========================================================
#                 SETUP WIZARD (VIEWS/MODAL)
# =========================================================

class SetupWizardView(ui.LayoutView):

    TOTAL_STEPS = 3

    def __init__(self, bot: commands.Bot, invoker: discord.User):
        super().__init__(timeout=None)

        self.bot = bot
        self.invoker = invoker
        self.page = 0

        self.help_mode = False
        self._previous_page = None

        self.target_channel = None
        self.category = None
        self.role = None
        self.panel_title = None
        self.panel_desc = None
        self.log_channel = None

        # 🔥 Alles deaktiviert beim Start
        self.cached_config = {
            "autoclose_hours": 0,
            "remind_minutes": 0,
            "reopen_hours": 0,
            "ping_throttle_minutes": 0,
        }

        self._build()

    def _can_continue_from_page(self) -> bool:
        if self.page == 1:
            return all([
                self.target_channel,
                self.category,
                self.role,
                self.panel_title,
                self.panel_desc
            ])
        return True

    def _build_help_container(self):

        help_container = discord.ui.Container(
            accent_color=get_current_colour().value
        )

        # =====================================================
        # HEADER
        # =====================================================

        help_container.add_item(discord.ui.TextDisplay(
            "# Ticket Setup – Hilfe\n"
            f"**Schritt {self.page}/{self.TOTAL_STEPS}**\n"
            "Erklärung zu dieser Seite"
        ))

        help_container.add_item(discord.ui.Separator())

        # =====================================================
        # PAGE 0 – Willkommen
        # =====================================================

        if self.page == 0:

            help_container.add_item(discord.ui.TextDisplay(
                "## Überblick\n\n"
                "Dieser Wizard richtet dein komplettes Ticket-System ein."
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_punkt:1141303896745201696> **Panel-Kanal** festlegen\n"
                f"<:Astra_punkt:1141303896745201696> **Ticket-Kategorie** definieren\n"
                f"<:Astra_punkt:1141303896745201696> **Support-Rolle** bestimmen\n"
                f"<:Astra_punkt:1141303896745201696> **Ticketlog-Kanal:** festlegen(optional)\n"
                f"<:Astra_punkt:1141303896745201696> Embed-Inhalt anpassen\n"
                f"<:Astra_punkt:1141303896745201696> Optionale Automationen aktivieren"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_light_on:1141303864134467675> Du kannst jederzeit zurückgehen "
                "und Einstellungen ändern, bevor das Panel erstellt wird."
            ))

        # =====================================================
        # PAGE 1 – Panel Einstellungen
        # =====================================================

        elif self.page == 1:

            help_container.add_item(discord.ui.TextDisplay(
                "## Panel Einstellungen"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Panel-Kanal\n"
                f"<:Astra_punkt:1141303896745201696> Hier wird das Ticket-Panel gepostet\n"
                f"<:Astra_punkt:1141303896745201696> Nutzer starten Tickets von dort\n"
                f"<:Astra_punkt:1141303896745201696> Sollte öffentlich sichtbar sein"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Ticket-Kategorie\n"
                f"<:Astra_punkt:1141303896745201696> Neue Tickets landen automatisch hier\n"
                f"<:Astra_punkt:1141303896745201696> Empfehlung: Eigene Kategorie nur für Tickets"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Support-Rolle\n"
                f"<:Astra_punkt:1141303896745201696> Diese Rolle erhält Zugriff auf Tickets\n"
                f"<:Astra_punkt:1141303896745201696> Ohne Rolle kann kein Support arbeiten\n"
                f"<:Astra_x:1141303954555289600> Pflichtfeld"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Log-Kanal (optional)\n"
                f"<:Astra_punkt:1141303896745201696> Hier werden Ticket Aktionen geloggt\n"
                f"<:Astra_punkt:1141303896745201696> z.B. Ticket erstellt / geschlossen\n"
                f"<:Astra_punkt:1141303896745201696> Sehr hilfreich für Moderation\n"
                f"<:Astra_accept:1141303821176422460> Optional"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Titel & Beschreibung\n"
                f"<:Astra_punkt:1141303896745201696> Bestimmt das Aussehen deines Panels\n"
                f"<:Astra_punkt:1141303896745201696> Hier kannst du Hinweise oder Regeln einfügen\n"
                f"<:Astra_x:1141303954555289600> Pflichtfeld"
            ))
            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_light_on:1141303864134467675> Du kannst jederzeit zurückgehen "
                "und Einstellungen ändern, bevor das Panel erstellt wird."
            ))

        # =====================================================
        # PAGE 2 – Automatische Funktionen
        # =====================================================

        elif self.page == 2:

            help_container.add_item(discord.ui.TextDisplay(
                "## Automatische Funktionen"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Auto-Close\n"
                f"<:Astra_punkt:1141303896745201696> Schließt Tickets nach Inaktivität\n"
                f"<:Astra_punkt:1141303896745201696> Hilft, alte Tickets automatisch aufzuräumen\n"
                f"<:Astra_accept:1141303821176422460> Empfohlen bei großen Servern"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Reminder\n"
                f"<:Astra_punkt:1141303896745201696> Sendet Erinnerungen bei Inaktivität\n"
                f"<:Astra_punkt:1141303896745201696> Kann Support oder User benachrichtigen"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Reopen\n"
                f"<:Astra_punkt:1141303896745201696> Erlaubt Wiederöffnen geschlossener Tickets\n"
                f"<:Astra_punkt:1141303896745201696> Innerhalb eines definierten Zeitraums"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "### Ping-Throttle\n"
                f"<:Astra_punkt:1141303896745201696> Begrenzt Support-Pings\n"
                f"<:Astra_punkt:1141303896745201696> Verhindert Spam"
            ))
            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_light_on:1141303864134467675> Du kannst jederzeit zurückgehen "
                "und Einstellungen ändern, bevor das Panel erstellt wird."
            ))

        # =====================================================
        # PAGE 3 – Abschluss
        # =====================================================

        else:

            help_container.add_item(discord.ui.TextDisplay(
                "## Abschluss & Erstellung"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                "Hier siehst du eine Zusammenfassung aller Einstellungen.\n\n"
                "Folgende Felder müssen gesetzt sein:"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_punkt:1141303896745201696> Panel-Kanal\n"
                f"<:Astra_punkt:1141303896745201696> Ticket-Kategorie\n"
                f"<:Astra_punkt:1141303896745201696> Support-Rolle\n"
                f"<:Astra_punkt:1141303896745201696> Ticketlog-Kanal\n"
                f"<:Astra_punkt:1141303896745201696> Titel\n"
                f"<:Astra_punkt:1141303896745201696> Beschreibung"
            ))

            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_accept:1141303821176422460> Wenn alles korrekt ist, "
                "kann das Ticket-Panel erstellt werden."
            ))
            help_container.add_item(discord.ui.Separator())

            help_container.add_item(discord.ui.TextDisplay(
                f"<:Astra_light_on:1141303864134467675> Du kannst jederzeit zurückgehen "
                "und Einstellungen ändern, bevor das Panel erstellt wird."
            ))

        # =====================================================
        # BACK BUTTON
        # =====================================================

        help_container.add_item(discord.ui.Separator())

        back_btn = discord.ui.Button(
            label="Zurück",
            emoji="<:Astra_arrow_backwards:1392540551546671348>",
            style=discord.ButtonStyle.secondary
        )

        async def back_cb(interaction):
            self.help_mode = False
            self.page = self._previous_page
            self._build()
            await interaction.response.edit_message(view=self)

        back_btn.callback = back_cb

        help_container.add_item(discord.ui.ActionRow(back_btn))

        return help_container

    async def _create_panel(self, interaction: discord.Interaction):

        # Nur Ersteller darf
        if interaction.user.id != self.invoker.id:
            return await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> Nur der Ersteller darf diesen Wizard bedienen.",
                ephemeral=True
            )

        guild = interaction.guild
        if not guild:
            return

        # Sicherheit
        assert self.target_channel and self.category and self.role
        assert self.panel_title and self.panel_desc

        chan = guild.get_channel(int(self.target_channel.id)) \
               or await guild.fetch_channel(int(self.target_channel.id))
        cat = guild.get_channel(int(self.category.id))
        role = guild.get_role(int(self.role.id))

        if not isinstance(chan, discord.TextChannel):
            return await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> Der gewählte Kanal ist kein Textkanal.",
                ephemeral=True
            )

        if not isinstance(cat, discord.CategoryChannel):
            return await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> Die gewählte Kategorie existiert nicht mehr.",
                ephemeral=True
            )

        if role is None:
            return await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> Die gewählte Rolle existiert nicht mehr.",
                ephemeral=True
            )

        # =========================
        # DB speichern
        # =========================
        panel_key = str(uuid.uuid4())
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO ticketsystem(guildID, channelID, thema, description, roleID, categoryID, panel_key)
                        VALUES (%s, %s, %s, %s, %s, %s, %s) AS new
                    ON DUPLICATE KEY UPDATE thema       = new.thema,
                                            description = new.description,
                                            roleID      = new.roleID,
                                            categoryID  = new.categoryID
                    """,
                    (guild.id, chan.id, self.panel_title, self.panel_desc, role.id, cat.id, panel_key),
                )

        # =========================
        # Panel Embed
        # =========================
        panel = mk_embed(
            title=self.panel_title,
            description=self.panel_desc,
            color=ASTRA_BLUE,
            thumb=guild.icon.url if guild.icon else None,
            footer="Klicke auf den Button, um ein Ticket zu erstellen!"
        )

        msg = await chan.send(
            embed=panel,
            view=TicketOpenView(self.bot)
        )

        # panelMsgID nachziehen
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE ticketsystem SET panelMsgID=%s WHERE guildID=%s AND channelID=%s AND thema=%s",
                    (msg.id, guild.id, chan.id, self.panel_title)
                )
        await conn.commit()


        # Neue Erfolgs-View bauen
        success_view = discord.ui.LayoutView()

        container = discord.ui.Container(
            accent_color=discord.Colour.green().value
        )

        container.add_item(discord.ui.TextDisplay(
            "## ✅ Ticket-Panel erstellt\n\n"
            f"Das Panel wurde erfolgreich in {chan.mention} erstellt.\n\n"
            "Der Setup-Wizard ist abgeschlossen."
        ))

        success_view.add_item(container)

        # Wizard ersetzen durch Erfolgsanzeige
        await interaction.response.edit_message(view=success_view)

    # =========================================================
    # BUILD
    # =========================================================

    def _progress_bar(self):
        if self.page == 0:
            return "░" * 14

        filled = int(self.page / self.TOTAL_STEPS * 14)
        return "█" * filled + "░" * (14 - filled)

    def _build(self):
        self.clear_items()

        if self.help_mode:
            help_container = self._build_help_container()
            self.add_item(help_container)
            return

        container = discord.ui.Container(
            accent_color=get_current_colour().value
        )

        def fmt(x):
            if not x:
                return "`Nicht gesetzt`"
            return getattr(x, "mention", getattr(x, "name", "Gesetzt"))

        current_step = self.page  # page 0 bleibt 0

        # =====================================================
        # HEADER SECTION (Titel links + Help rechts)
        # =====================================================

        help_btn = discord.ui.Button(
            emoji="<:Astra_support:1141303923752325210>",
            style=discord.ButtonStyle.secondary
        )

        async def help_cb(interaction):
            self.help_mode = True
            self._previous_page = self.page
            self._build()
            await interaction.response.edit_message(view=self)

        help_btn.callback = help_cb

        header_section = discord.ui.Section(
            discord.ui.TextDisplay(
                "# Ticket Setup\n"
                f"**Schritt {current_step}/{self.TOTAL_STEPS}**\n"
                f"`{self._progress_bar()}`"
            ),
            accessory=help_btn
        )

        container.add_item(header_section)
        container.add_item(discord.ui.Separator())

        # Aktuelle Panel Daten
        container.add_item(discord.ui.TextDisplay(
            "## Aktuelle Konfiguration\n"
            f"<:Astra_punkt:1141303896745201696> **Kanal:** {fmt(self.target_channel)}\n"
            f"<:Astra_punkt:1141303896745201696> **Kategorie:** {fmt(self.category)}\n"
            f"<:Astra_punkt:1141303896745201696> **Support-Rolle:** {fmt(self.role)}\n"
            f"<:Astra_punkt:1141303896745201696> **Log-Kanal:** {fmt(self.log_channel)}\n\n"
            f"<:Astra_punkt:1141303896745201696> **Titel:** {self.panel_title or '`Nicht gesetzt`'}\n"
            f"<:Astra_punkt:1141303896745201696> **Beschreibung:** {self.panel_desc or '`Nicht gesetzt`'}"
        ))

        container.add_item(discord.ui.Separator())

        # =====================================================
        # PAGE 0 – Willkommen
        # =====================================================
        if self.page == 0:

            container.add_item(discord.ui.TextDisplay(
                "## Willkommen\n"
                "Dieser Wizard führt dich Schritt für Schritt durch das Setup."
            ))

            start = discord.ui.Button(
                label="Setup starten",
                emoji="<:Astra_boost:1141303827107164270>",
                style=discord.ButtonStyle.success
            )

            async def start_cb(interaction):
                await self._switch(interaction, 1)

            start.callback = start_cb
            container.add_item(discord.ui.ActionRow(start))

        # =====================================================
        # PAGE 1 – Panel Settings
        # =====================================================
        elif self.page == 1:

            container.add_item(discord.ui.TextDisplay("## Panel Einstellungen"))

            ch = discord.ui.ChannelSelect(
                placeholder="📢 Panel-Kanal wählen",
                channel_types=[discord.ChannelType.text]
            )

            async def ch_cb(interaction):
                self.target_channel = ch.values[0]
                self._build()
                await interaction.response.edit_message(view=self)

            ch.callback = ch_cb
            container.add_item(discord.ui.ActionRow(ch))

            cat = discord.ui.ChannelSelect(
                placeholder="🗂 Ticket-Kategorie wählen",
                channel_types=[discord.ChannelType.category]
            )

            async def cat_cb(interaction):
                self.category = cat.values[0]
                self._build()
                await interaction.response.edit_message(view=self)

            cat.callback = cat_cb
            container.add_item(discord.ui.ActionRow(cat))

            role = discord.ui.RoleSelect(
                placeholder="🛡 Support-Rolle wählen"
            )

            async def role_cb(interaction):
                self.role = role.values[0]
                self._build()
                await interaction.response.edit_message(view=self)

            role.callback = role_cb
            container.add_item(discord.ui.ActionRow(role))

            # =========================
            # LOG CHANNEL (OPTIONAL)
            # =========================

            log = discord.ui.ChannelSelect(
                placeholder="📜 Log-Kanal wählen (optional)",
                channel_types=[discord.ChannelType.text],
                min_values=0,
                max_values=1
            )

            async def log_cb(interaction):
                self.log_channel = log.values[0] if log.values else None
                self._build()
                await interaction.response.edit_message(view=self)

            log.callback = log_cb
            container.add_item(discord.ui.ActionRow(log))

            text_btn = discord.ui.Button(
                label="Titel & Beschreibung bearbeiten",
                emoji="📝",
                style=discord.ButtonStyle.primary
            )

            async def text_cb(interaction):
                await interaction.response.send_modal(PanelTextModal(self))

            text_btn.callback = text_cb
            container.add_item(discord.ui.ActionRow(text_btn))

        # =====================================================
        # PAGE 2 – System Settings (Wizard Only)
        # =====================================================
        elif self.page == 2:

            # 🔥 Schöne Anzeige
            def show_status(key):
                val = int(self.cached_config.get(key, 0) or 0)

                if val <= 0:
                    return "<:Astra_x:1141303954555289600> Deaktiviert"

                pretty = format_native_value(key, val)
                return f"<:Astra_accept:1141303821176422460> Aktiv ({pretty})"

            container.add_item(discord.ui.TextDisplay(
                "## Automatische Funktionen\n\n"
                f"<:Astra_punkt:1141303896745201696> **Auto-Close:** {show_status('autoclose_hours')}\n"
                f"<:Astra_punkt:1141303896745201696> **Reminder:** {show_status('remind_minutes')}\n"
                f"<:Astra_punkt:1141303896745201696> **Reopen:** {show_status('reopen_hours')}\n"
                f"<:Astra_punkt:1141303896745201696> **Ping-Throttle:** {show_status('ping_throttle_minutes')}"
            ))

            container.add_item(discord.ui.Separator())

            # ============================
            # OPTIONS
            # ============================

            reminder_ping_options = [
                ("15 Minuten", "15m"),
                ("30 Minuten", "30m"),
                ("1 Stunde", "1h"),
                ("2 Stunden", "2h"),
                ("6 Stunden", "6h"),
                ("12 Stunden", "12h"),
                ("1 Tag", "1d"),
                ("2 Tage", "2d"),
                ("7 Tage", "7d"),
                ("Deaktivieren", "0"),
            ]

            autoclose_options = [
                ("1 Stunde", "1h"),
                ("2 Stunden", "2h"),
                ("6 Stunden", "6h"),
                ("12 Stunden", "12h"),
                ("1 Tag", "1d"),
                ("2 Tage", "2d"),
                ("7 Tage", "7d"),
                ("Deaktivieren", "0"),
            ]

            reopen_options = [
                ("1 Stunde", "1h"),
                ("12 Stunden", "12h"),
                ("1 Tag", "1d"),
                ("2 Tage", "2d"),
                ("3 Tage", "3d"),
                ("7 Tage", "7d"),
                ("14 Tage", "14d"),
                ("Deaktivieren", "0"),
            ]

            # ============================
            # SELECT BUILDER
            # ============================

            for label, key in [
                ("Auto-Close", "autoclose_hours"),
                ("Reminder", "remind_minutes"),
                ("Reopen", "reopen_hours"),
                ("Ping-Throttle", "ping_throttle_minutes"),
            ]:

                if key == "autoclose_hours":
                    used_options = autoclose_options
                elif key == "reopen_hours":
                    used_options = reopen_options
                else:
                    used_options = reminder_ping_options

                select = discord.ui.Select(
                    placeholder=f"{label} einstellen",
                    options=[
                        discord.SelectOption(label=o[0], value=o[1])
                        for o in used_options
                    ]
                )

                async def cb(interaction, select=select, key=key):
                    val = select.values[0]

                    try:
                        parsed = parse_duration_to_native(key, val, None)
                    except Exception:
                        return await interaction.response.send_message(
                            "Ungültiges Format.",
                            ephemeral=True
                        )

                    self.cached_config[key] = parsed or 0

                    self._build()
                    await interaction.response.edit_message(view=self)

                select.callback = cb
                container.add_item(discord.ui.ActionRow(select))

        # =====================================================
        # PAGE 3 – Final
        # =====================================================
        elif self.page == 3:

            def show(val):
                return "<:Astra_x:1141303954555289600> Deaktiviert" if not val else f"<:Astra_accept:1141303821176422460> Aktiv (`{val}`)"

            cfg = self.cached_config

            container.add_item(discord.ui.TextDisplay(
                "## Abschluss & Übersicht\n\n"
                f"<:Astra_punkt:1141303896745201696> **Auto-Close:** {show(cfg['autoclose_hours'])}\n"
                f"<:Astra_punkt:1141303896745201696> **Reminder:** {show(cfg['remind_minutes'])}\n"
                f"<:Astra_punkt:1141303896745201696> **Reopen:** {show(cfg['reopen_hours'])}\n"
                f"<:Astra_punkt:1141303896745201696> **Ping-Throttle:** {show(cfg['ping_throttle_minutes'])}"
            ))

            container.add_item(discord.ui.Separator())

            create = discord.ui.Button(
                label="Panel erstellen",
                emoji="<:Astra_accept:1141303821176422460>",
                style=discord.ButtonStyle.success
            )

            async def create_cb(interaction):
                if not await self.validate():
                    return await interaction.response.send_message(
                        "⚠ Pflichtfelder fehlen.",
                        ephemeral=True
                    )

                # 🔥 Erst hier DB schreiben
                await set_guild_config(
                    self.bot.pool,
                    interaction.guild.id,
                    **self.cached_config
                )

                await self._create_panel(interaction)

            create.callback = create_cb
            container.add_item(discord.ui.ActionRow(create))

        # =====================================================
        # Navigation
        # =====================================================

        if self.page == 1 and not self._can_continue_from_page():
            container.add_item(discord.ui.TextDisplay(
                "<:Astra_x:1141303954555289600> Alle Pflichtfelder müssen gesetzt sein, um fortzufahren!"
            ))
            container.add_item(discord.ui.Separator())

        nav = []

        if self.page > 0:
            back = discord.ui.Button(label="Zurück", emoji="<:Astra_arrow_backwards:1392540551546671348>", style=discord.ButtonStyle.secondary)
            async def back_cb(interaction):
                await self._switch(interaction, self.page - 1)
            back.callback = back_cb
            nav.append(back)

        if 1 <= self.page < self.TOTAL_STEPS:
            can_continue = self._can_continue_from_page()

            nxt = discord.ui.Button(
                label="Weiter",
                emoji="<:Astra_arrow:1141303823600717885>",
                style=discord.ButtonStyle.primary,
                disabled=not can_continue
            )

            async def next_cb(interaction):
                await self._switch(interaction, self.page + 1)

            nxt.callback = next_cb
            nav.append(nxt)

        cancel = discord.ui.Button(label="Abbrechen", emoji="<:Astra_x:1141303954555289600>", style=discord.ButtonStyle.danger)

        async def cancel_cb(interaction: discord.Interaction):
            await interaction.response.defer()
            await interaction.delete_original_response()

        cancel.callback = cancel_cb
        nav.append(cancel)

        container.add_item(discord.ui.ActionRow(*nav))

        self.add_item(container)

    async def _switch(self, interaction, page: int):
        self.page = page
        self._build()
        await interaction.response.edit_message(content=None, view=self)

    async def validate(self):
        return all([
            self.target_channel,
            self.category,
            self.role,
            self.panel_title,
            self.panel_desc
        ])


# =========================================================
#        TICKET CONTROL-CENTER (Components V2 Container)
# =========================================================

class _EditPanelTextModal(discord.ui.Modal, title="Panel-Texte bearbeiten"):
    def __init__(self, view: "ConfigCenterView", *, init_title: str = "", init_desc: str = ""):
        super().__init__()
        self.view = view
        self.inp_title = discord.ui.TextInput(label="Ticket Titel", default=init_title[:256], max_length=256, required=False)
        self.inp_desc = discord.ui.TextInput(label="Ticket Beschreibung", default=init_desc[:4000], style=discord.TextStyle.paragraph, max_length=4000, required=False)
        self.add_item(self.inp_title)
        self.add_item(self.inp_desc)

    async def on_submit(self, interaction: discord.Interaction):
        await self.view.apply_text_changes(
            interaction,
            title=str(self.inp_title.value or ""),
            description=str(self.inp_desc.value or ""),
        )


class ConfigCenterView(ui.LayoutView):
    """Interaktive Verwaltung für Ticket-Panels mit Tabs.

    Tabs:
      0 Übersicht, 1 Panel bearbeiten, 2 Discord-Zuordnungen,
      3 Ticket-Einstellungen, 4 Erinnerungen, 5 Protokollierung
    """

    def __init__(self, bot: commands.Bot, invoker: discord.User, guild: discord.Guild):
        super().__init__(timeout=180)
        self.bot = bot
        self.invoker = invoker
        self.guild = guild
        self.active_tab = 0
        self.selected_channel_id: Optional[int] = None
        self._panels_cache: list[dict] = []
        self._selected_panel: Optional[dict] = None
        self._loading = False
        self.ephemeral = True
        # Eindeutiger Namespace für diese View-Instanz zur Vermeidung von Duplicate-Custom-ID Fehlern
        self._ns = uuid.uuid4().hex[:12]
        # Zusatz-Caches (guild-weit)
        self._log_channel_id: Optional[int] = None
        self._guild_cfg: dict = {}

    def _cid(self, name: str) -> str:
        """Erzeugt eine eindeutige custom_id für eine Komponente innerhalb dieser View."""
        cid = f"cfg_{self._ns}_{name}"
        if len(cid) > 100:
            # Falls zu lang, kürzen wir den Namen, aber behalten den Namespace
            cid = cid[:100]
        return cid

    async def initialize(self, *, selected_channel_id: Optional[int] = None, active_tab: int = 0):
        """Zentrale Initialisierung der View.

        - setzt eine vorgewählte Panel-Channel-ID, falls übergeben
        - lädt Panels und Extras
        - sorgt dafür, dass `selected_channel_id` und `_selected_panel` konsistent sind
        - baut die View erst nach vollständiger Initialisierung

        Gibt die View selbst zurück, damit sie inline verwendet werden kann.
        """
        if selected_channel_id is not None:
            try:
                self.selected_channel_id = int(selected_channel_id)
            except Exception:
                self.selected_channel_id = None
        await self._load_panels()
        await self._load_extras()
        self.active_tab = int(active_tab)
        self._build()
        return self

    # ---------------- Data helpers -----------------
    async def _load_panels(self):
        if self._loading:
            return
        self._loading = True
        panels: list[dict] = []
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ticketsystem'"
                    )
                    cols = [r[0] for r in await cur.fetchall()]
                    has_key = "panel_key" in cols
                    has_desc = "description" in cols
                    has_msg_id = "panelMsgID" in cols

                    q_cols = ["channelID", "thema"]
                    if has_desc: q_cols.append("description")
                    if has_key: q_cols.append("panel_key")
                    if has_msg_id: q_cols.append("panelMsgID")
                    q_cols.extend(["roleID", "categoryID"])

                    await cur.execute(f"SELECT {', '.join(q_cols)} FROM ticketsystem WHERE guildID=%s", (self.guild.id,))
                    rows = await cur.fetchall()
                    col_map = {name: i for i, name in enumerate(q_cols)}

                    for r in rows:
                        panels.append({
                            "channel_id": int(r[col_map["channelID"]]),
                            "thema": r[col_map["thema"]] or "",
                            "description": r[col_map["description"]] if has_desc else "",
                            "panel_key": str(r[col_map["panel_key"]]) if has_key and r[col_map["panel_key"]] else None,
                            "role_id": int(r[col_map["roleID"]]) if r[col_map["roleID"]] else None,
                            "category_id": int(r[col_map["categoryID"]]) if r[col_map["categoryID"]] else None,
                            "panel_message_id": int(r[col_map["panelMsgID"]]) if has_msg_id and r[col_map["panelMsgID"]] else None,
                        })
        finally:
            self._loading = False
            self._panels_cache = panels
            if self.selected_channel_id is not None and not any(int(p["channel_id"]) == int(self.selected_channel_id) for p in panels):
                self.selected_channel_id = None
            self._selected_panel = next((p for p in panels if self.selected_channel_id is not None and int(p["channel_id"]) == int(self.selected_channel_id)), None)

    async def _load_extras(self):
        """Lädt zusätzliche, nicht panel-gebundene Werte (z.B. Log-Kanal)."""
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channelID, COALESCE(status,1) FROM ticketlog WHERE guildID=%s", (self.guild.id,))
                    row = await cur.fetchone()
                    self._log_channel_id = int(row[0]) if row and row[0] and (len(row)==1 or int(row[1])==1) else None
            # Serverweite Ticket-Einstellungen (autoclose, reopen, reminder, ping-throttle)
            self._guild_cfg = await get_guild_config(self.bot.pool, self.guild.id)  # type: ignore[attr-defined]
        except Exception:
            # Fehler beim Laden separat behandeln → UI zeigt dann '—'
            self._log_channel_id = None
            self._guild_cfg = {}

    def _panel_label(self, p: dict) -> str:
        ch = self.guild.get_channel(int(p["channel_id"]))
        ch_name = f"#{ch.name}" if isinstance(ch, discord.abc.GuildChannel) else f"#{p['channel_id']}"
        thema = (p.get("thema") or "").strip()
        return f"{ch_name} – {thema}" if thema else ch_name

    # ---------------- Actions -----------------
    async def apply_text_changes(self, interaction: discord.Interaction, *, title: str, description: str):
        if not self._selected_panel:
            return await interaction.response.send_message("Kein Panel ausgewählt.", ephemeral=True)
        ch_id = int(self._selected_panel["channel_id"])
        # Update DB-Thema & Beschreibung
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE ticketsystem SET thema=%s, description=%s WHERE guildID=%s AND channelID=%s",
                        (title, description, self.guild.id, ch_id),
                    )
        except Exception:
            return await interaction.response.send_message("Fehler beim Speichern des Themas.", ephemeral=True)

        # Panel-Nachricht aktualisieren, wenn message_id vorhanden
        msg_id = self._selected_panel.get("panel_message_id")
        if msg_id:
            try:
                await api_update_ticket_panel(
                    self.bot,
                    guild_id=self.guild.id,
                    channel_id=ch_id,
                    message_id=int(msg_id),
                    title=title or None,
                    description=description or None,
                )
            except FileNotFoundError:
                await interaction.response.send_message("Die Panel-Nachricht wurde nicht gefunden. Text wurde gespeichert, aber die Nachricht konnte nicht aktualisiert werden.", ephemeral=True)
                await self.refresh(interaction)
                return
            except Exception:
                await interaction.response.send_message("Fehler beim Aktualisieren der Panel-Nachricht.", ephemeral=True)
                await self.refresh(interaction)
                return

        await interaction.response.send_message("<:Astra_accept:1141303821176422460> Änderungen gespeichert.", ephemeral=True)
        await self.refresh(interaction, edit_existing=True)

    async def _set_role(self, interaction: discord.Interaction, role: Optional[discord.Role]):
        if not self._selected_panel:
            return await interaction.response.send_message("Kein Panel ausgewählt.", ephemeral=True)
        ch_id = int(self._selected_panel["channel_id"])
        rid = role.id if role else None
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE ticketsystem SET roleID=%s WHERE guildID=%s AND channelID=%s",
                        (rid, self.guild.id, ch_id),
                    )
        except Exception:
            return await interaction.response.send_message("Fehler beim Speichern der Rolle.", ephemeral=True)
        await interaction.response.send_message("<:Astra_accept:1141303821176422460> Support-Rolle aktualisiert.", ephemeral=True)
        await self.refresh(interaction, edit_existing=True)

    async def _set_category(self, interaction: discord.Interaction, category: Optional[discord.CategoryChannel]):
        if not self._selected_panel:
            return await interaction.response.send_message("Kein Panel ausgewählt.", ephemeral=True)
        ch_id = int(self._selected_panel["channel_id"])
        cid = category.id if isinstance(category, discord.CategoryChannel) else None
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE ticketsystem SET categoryID=%s WHERE guildID=%s AND channelID=%s",
                        (cid, self.guild.id, ch_id),
                    )
        except Exception:
            return await interaction.response.send_message("Fehler beim Speichern der Kategorie.", ephemeral=True)
        await interaction.response.send_message("<:Astra_accept:1141303821176422460> Kategorie aktualisiert.", ephemeral=True)
        await self.refresh(interaction, edit_existing=True)

    async def _move_panel(self, interaction: discord.Interaction, new_channel: discord.TextChannel):
        """Sicheres Verschieben gemäß Vorgabe."""
        if not self._selected_panel:
            return await interaction.response.send_message("Kein Panel ausgewählt.", ephemeral=True)
        old_ch_id = int(self._selected_panel["channel_id"])
        msg_id = self._selected_panel.get("panel_message_id")
        # Lade aktuelle Parameter für Publish
        thema = (self._selected_panel.get("thema") or "").strip() or "Tickets"
        role = self.guild.get_role(self._selected_panel.get("role_id") or 0)
        cat = self.guild.get_channel(self._selected_panel.get("category_id") or 0)
        role_id = role.id if role else 0
        cat_id = cat.id if isinstance(cat, discord.CategoryChannel) else 0
        desc = "Nutze die Schaltfläche, um ein Ticket zu erstellen."

        # 1) Neue Nachricht posten (api_publish_ticket_panel übernimmt DB-Update für neuen channelID Eintrag)
        try:
            res = await api_publish_ticket_panel(
                self.bot,
                guild_id=self.guild.id,
                channel_id=new_channel.id,
                category_id=cat_id,
                role_id=role_id,
                title=thema,
                description=desc,
            )
        except PermissionError:
            return await interaction.response.send_message("Fehlende Berechtigung im Zielkanal.", ephemeral=True)
        except Exception:
            return await interaction.response.send_message("Veröffentlichung im Zielkanal fehlgeschlagen.", ephemeral=True)

        new_msg_id = int(res.get("message_id"))

        # 2) Alte Nachricht löschen (Best Effort) und alten Datensatz entfernen
        try:
            old_ch = self.guild.get_channel(old_ch_id) or await self.guild.fetch_channel(old_ch_id)
            if msg_id and isinstance(old_ch, discord.TextChannel):
                try:
                    await old_ch.get_partial_message(int(msg_id)).delete()
                except Exception:
                    # Teilfehler: wird gemeldet
                    await interaction.response.send_message("Panel verschoben, aber alte Nachricht konnte nicht gelöscht werden.", ephemeral=True)
            # Alten Panel-Eintrag entfernen, damit kein Duplikat bleibt
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM ticketsystem WHERE guildID=%s AND channelID=%s",
                        (self.guild.id, old_ch_id),
                    )
        except Exception:
            # Kein harter Fail – der neue Eintrag existiert bereits
            pass

        await interaction.response.send_message(
            f"<:Astra_accept:1141303821176422460> Panel in {new_channel.mention} verschoben (Nachricht {new_msg_id}).",
            ephemeral=True,
        )
        # Neu laden
        self.selected_channel_id = int(new_channel.id)
        await self.refresh(interaction, edit_existing=True)

    async def _delete_panel(self, interaction: discord.Interaction):
        """Panel sicher löschen: zuerst Discord-Nachricht (wenn vorhanden), dann DB-Eintrag.
        Anforderungen:
        - Ist die Nachricht bereits weg (404), dennoch DB-Eintrag löschen.
        - Bei fehlenden Berechtigungen (403) NICHT den DB-Eintrag löschen.
        - Niemals aktive Tickets (ticketsystem_channels) anfassen.
        """
        if not self._selected_panel:
            return await interaction.response.send_message("Kein Panel ausgewählt.", ephemeral=True)

        ch_id = int(self._selected_panel["channel_id"])
        msg_id = self._selected_panel.get("panel_message_id")

        # 1) Versuche, die Panel-Nachricht zu löschen (Best Effort / 403 stoppt)
        try:
            ch = self.guild.get_channel(ch_id) or await self.guild.fetch_channel(ch_id)
            if msg_id and isinstance(ch, discord.TextChannel):
                try:
                    await ch.get_partial_message(int(msg_id)).delete()
                except discord.Forbidden:
                    return await interaction.response.send_message(
                        "<:Astra_x:1141303954555289600> Mir fehlen Berechtigungen, um die Panel-Nachricht zu löschen.",
                        ephemeral=True,
                    )
                except discord.NotFound:
                    # Bereits gelöscht → ok, weiter mit DB
                    pass
                except Exception:
                    # Unerwarteter Fehler beim Löschen → abbrechen, um Konsistenz nicht zu gefährden
                    return await interaction.response.send_message(
                        "<:Astra_x:1141303954555289600> Die Panel-Nachricht konnte nicht gelöscht werden.",
                        ephemeral=True,
                    )
        except Exception:
            # Kanal nicht auffindbar o.ä. → wir versuchen dennoch, den DB-Eintrag zu löschen
            pass

        # 2) Panel-Konfiguration entfernen (ticketsystem). Niemals ticketsystem_channels anfassen!
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM ticketsystem WHERE guildID=%s AND channelID=%s",
                        (self.guild.id, ch_id),
                    )
        except Exception:
            return await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> Der Datenbankeintrag konnte nicht entfernt werden. Bitte erneut versuchen.",
                ephemeral=True,
            )

        await interaction.response.send_message(
            "<:Astra_accept:1141303821176422460> Panel wurde gelöscht.",
            ephemeral=True,
        )
        # UI neu laden
        self.selected_channel_id = None
        await self.refresh(interaction, edit_existing=True)

    async def refresh(self, interaction: discord.Interaction, *, edit_existing: bool = True):
        await self._load_panels()
        await self._load_extras()
        self._build()
        # Robust bearbeiten: abhängig vom Response-State
        try:
            if edit_existing:
                if interaction.response.is_done():
                    # IS_COMPONENTS_V2 Fix: content explizit None setzen, falls LayoutView es befüllt
                    await interaction.edit_original_response(content=None, view=self)
                else:
                    await interaction.response.edit_message(content=None, view=self)
        except discord.NotFound:
            pass

    # ---------------- UI build -----------------
    def _build(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=get_current_colour().value)

        # Header
        container.add_item(discord.ui.TextDisplay("# Ticket-Verwaltung\nBitte wähle zunächst ein Ticket-Panel aus, das du anzeigen oder bearbeiten möchtest."))
        container.add_item(discord.ui.Separator())

        # Auswahl der Panels
        async def panel_select_cb(inter: discord.Interaction, select: discord.ui.Select):
            try:
                self.selected_channel_id = int(select.values[0])
            except Exception:
                self.selected_channel_id = None
            # Bei neuer Auswahl auf erste Registerkarte zurückspringen
            self.active_tab = 0
            await self.refresh(inter)

        select_options: list[discord.SelectOption] = []
        if not self._panels_cache:
            # Lazy load sync is not available here; will show empty state until refresh()
            pass
        else:
            for p in self._panels_cache:
                select_options.append(discord.SelectOption(
                    label=self._panel_label(p)[:100],
                    value=str(p["channel_id"]),
                    description=str(p["channel_id"]),
                    default=self.selected_channel_id == int(p["channel_id"]),
                ))

        if select_options:
            pid = self.selected_channel_id or 0
            # Wir verwenden eine eindeutige custom_id für das Select
            select = discord.ui.Select(
                custom_id=self._cid("panel_sel"),
                placeholder="Wähle ein Panel …", 
                min_values=1, 
                max_values=1, 
                options=select_options
            )
            async def _on_select(inter: discord.Interaction, s=select):
                await panel_select_cb(inter, s)
            select.callback = _on_select
            # Select im Container, aber in ActionRow verpackt (Discord-Anforderung)
            container.add_item(discord.ui.ActionRow(select))
        else:
            container.add_item(discord.ui.TextDisplay("> Keine Panels gefunden. Nutze **/ticket setup**, um eines zu erstellen."))

        container.add_item(discord.ui.Separator())

        # Bevor ein Panel ausgewählt wurde, keine Tabs/Content anzeigen
        if self.selected_channel_id is None or self._selected_panel is None:
            container.add_item(discord.ui.TextDisplay("> Noch kein Panel ausgewählt. Nutze die Auswahlliste oben, um fortzufahren."))
            # Footer / Close
            close_btn = discord.ui.Button(label="Schließen", style=discord.ButtonStyle.danger, emoji="✖", custom_id=self._cid("close_init"))

            async def close_cb(inter: discord.Interaction):
                await inter.response.defer()
                try:
                    await inter.delete_original_response()
                except Exception:
                    pass

            close_btn.callback = close_cb
            container.add_item(discord.ui.ActionRow(close_btn))
            self.add_item(container)
            return

        # Permanente Kategorienavigation (immer sichtbar)
        nav0 = discord.ui.Button(label="Übersicht", style=(discord.ButtonStyle.primary if self.active_tab == 0 else discord.ButtonStyle.secondary), emoji="📋", custom_id=self._cid("nav_0"))
        nav1 = discord.ui.Button(label="Panel gestalten", style=(discord.ButtonStyle.primary if self.active_tab == 1 else discord.ButtonStyle.secondary), emoji="📝", custom_id=self._cid("nav_1"))
        nav2 = discord.ui.Button(label="Discord‑Zuordnungen", style=(discord.ButtonStyle.primary if self.active_tab == 2 else discord.ButtonStyle.secondary), emoji="🧩", custom_id=self._cid("nav_2"))
        nav3 = discord.ui.Button(label="Ticket‑Verhalten", style=(discord.ButtonStyle.primary if self.active_tab == 3 else discord.ButtonStyle.secondary), emoji="⚙️", custom_id=self._cid("nav_3"))
        nav4 = discord.ui.Button(label="Erinnerungen", style=(discord.ButtonStyle.primary if self.active_tab == 4 else discord.ButtonStyle.secondary), emoji="⏰", custom_id=self._cid("nav_4"))
        nav5 = discord.ui.Button(label="Protokollierung", style=(discord.ButtonStyle.primary if self.active_tab == 5 else discord.ButtonStyle.secondary), emoji="🗒️", custom_id=self._cid("nav_5"))

        async def goto(inter: discord.Interaction, tab_idx: int):
            self.active_tab = tab_idx
            self._build()
            await inter.response.edit_message(content=None, view=self)

        nav0.callback = lambda inter: goto(inter, 0)
        nav1.callback = lambda inter: goto(inter, 1)
        nav2.callback = lambda inter: goto(inter, 2)
        nav3.callback = lambda inter: goto(inter, 3)
        nav4.callback = lambda inter: goto(inter, 4)
        nav5.callback = lambda inter: goto(inter, 5)

        container.add_item(discord.ui.ActionRow(nav0, nav1, nav2))
        container.add_item(discord.ui.ActionRow(nav3, nav4, nav5))
        container.add_item(discord.ui.Separator())

        # Übersicht
        if self.active_tab == 0:
            p = self._selected_panel
            ch = self.guild.get_channel(int(p["channel_id"]))
            role = self.guild.get_role(p.get("role_id") or 0)
            cat = self.guild.get_channel(p.get("category_id") or 0)
            msg_id = p.get("panel_message_id")
            info_lines = [
                "## Panel‑Informationen",
                f"**Panel‑Thema:** {p.get('thema') or '—'}",
                f"**Embed‑Titel:** {p.get('thema') or '—'}",
                f"**Panel‑Kanal:** {(ch.mention if isinstance(ch, discord.abc.GuildChannel) else ('#'+str(p['channel_id'])))}",
                f"**Ticket‑Kategorie:** {cat.name if isinstance(cat, discord.CategoryChannel) else '—'}",
                f"**Support‑Rolle:** {role.mention if role else '—'}",
                "",
                "## Veröffentlichungsstatus",
                f"{('✅ Veröffentlicht' if msg_id else '⏳ Nicht veröffentlicht')}",
            ]
            # Warnhinweise
            warnings: list[str] = []
            if not isinstance(ch, discord.TextChannel):
                warnings.append("⚠️ Panel‑Kanal existiert nicht mehr oder ist nicht sichtbar.")
            if not isinstance(cat, discord.CategoryChannel) and p.get("category_id"):
                warnings.append("⚠️ Zugewiesene Ticket‑Kategorie existiert nicht mehr.")
            if role is None and p.get("role_id"):
                warnings.append("⚠️ Zugewiesene Support‑Rolle existiert nicht mehr.")
            if warnings:
                info_lines += ["", "## Hinweise"] + warnings
            container.add_item(discord.ui.TextDisplay("\n".join(info_lines)))

            # Direkte Reparaturaktionen je nach Problem
            actions: list[discord.ui.Button] = []
            if (role is None and p.get("role_id")) or role is None:
                fix_role = discord.ui.Button(label="Rolle zuweisen", style=discord.ButtonStyle.primary, emoji="👥", custom_id=self._cid("tab0_fix_role"))
                async def _go_role(inter: discord.Interaction):
                    self.active_tab = 2
                    self._build()
                    await inter.response.edit_message(content=None, view=self)
                fix_role.callback = _go_role
                actions.append(fix_role)
            if (not isinstance(cat, discord.CategoryChannel) and p.get("category_id")) or not isinstance(cat, discord.CategoryChannel):
                fix_cat = discord.ui.Button(label="Kategorie festlegen", style=discord.ButtonStyle.primary, emoji="🗂️", custom_id=self._cid("tab0_fix_cat"))
                async def _go_cat(inter: discord.Interaction):
                    self.active_tab = 2
                    self._build()
                    await inter.response.edit_message(content=None, view=self)
                fix_cat.callback = _go_cat
                actions.append(fix_cat)
            if not isinstance(ch, discord.TextChannel):
                fix_ch = discord.ui.Button(label="Kanal auswählen", style=discord.ButtonStyle.primary, emoji="🧭", custom_id=self._cid("tab0_fix_ch"))
                async def _go_ch(inter: discord.Interaction):
                    self.active_tab = 2
                    self._build()
                    await inter.response.edit_message(content=None, view=self)
                fix_ch.callback = _go_ch
                actions.append(fix_ch)
            if actions:
                # Max 5 je Reihe – wir haben max. 3
                container.add_item(discord.ui.ActionRow(*actions))

        # Panel bearbeiten
        elif self.active_tab == 1:
            p = self._selected_panel
            ch = self.guild.get_channel(int(p["channel_id"]))
            lines = [
                "## Panel‑Gestaltung",
                "Bearbeite Titel, Beschreibung und Thema des Ticket‑Panels.",
                "",
                f"Aktueller Embed‑Titel: **{p.get('thema') or '—'}**",
                f"Panel‑Kanal: {(ch.mention if isinstance(ch, discord.abc.GuildChannel) else ('#'+str(p['channel_id'])))}",
                "",
                "Ändern: Öffne den Bearbeiten‑Dialog.",
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

            edit_btn = discord.ui.Button(label="Texte bearbeiten", style=discord.ButtonStyle.primary, emoji="📝", custom_id=self._cid("tab1_edit"))

            async def edit_cb(inter: discord.Interaction):
                modal = _EditPanelTextModal(self, init_title=p.get("thema") or "", init_desc=p.get("description") or "")
                await inter.response.send_modal(modal)

            edit_btn.callback = edit_cb
            container.add_item(discord.ui.ActionRow(edit_btn))

        # Discord-Zuordnungen
        elif self.active_tab == 2:
            # Einordnung anzeigen
            p = self._selected_panel
            role = self.guild.get_role(p.get("role_id") or 0)
            cat = self.guild.get_channel(p.get("category_id") or 0)
            lines = [
                "## Discord‑Zuordnungen",
                "Weise Rolle, Kategorie und Panel‑Zielkanal zu.",
                "",
                f"Aktuelle Support‑Rolle: {role.mention if role else '—'}",
                f"Aktuelle Ticket‑Kategorie: {cat.name if isinstance(cat, discord.CategoryChannel) else '—'}",
                "",
                "Wähle unten neue Zuordnungen aus, um sie zu speichern.",
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

            # Role select
            role_select = discord.ui.RoleSelect(placeholder="Support-Rolle wählen", min_values=0, max_values=1, custom_id=self._cid("tab2_role"))

            async def role_cb(inter: discord.Interaction):
                role = role_select.values[0] if role_select.values else None
                await self._set_role(inter, role)

            role_select.callback = role_cb
            container.add_item(discord.ui.ActionRow(role_select))

            # Category select
            cat_select = discord.ui.ChannelSelect(channel_types=[discord.ChannelType.category], placeholder="Ticket-Kategorie wählen", min_values=0, max_values=1, custom_id=self._cid("tab2_cat"))

            async def cat_cb(inter: discord.Interaction):
                cat = cat_select.values[0] if cat_select.values else None
                await self._set_category(inter, cat if isinstance(cat, discord.CategoryChannel) else None)

            cat_select.callback = cat_cb
            container.add_item(discord.ui.ActionRow(cat_select))

            # Move (Zielkanal ändern)
            txt_select = discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], placeholder="Zielkanal für Panel verschieben", min_values=1, max_values=1, custom_id=self._cid("tab2_move"))

            async def move_cb(inter: discord.Interaction):
                ch = txt_select.values[0] if txt_select.values else None
                if not isinstance(ch, discord.TextChannel):
                    return await inter.response.send_message("Bitte Textkanal wählen.", ephemeral=True)
                await self._move_panel(inter, ch)

            txt_select.callback = move_cb
            container.add_item(discord.ui.ActionRow(txt_select))

            # Panel löschen (Button)
            del_btn = discord.ui.Button(label="Panel löschen", style=discord.ButtonStyle.danger, emoji="🗑️", custom_id=self._cid("tab2_del"))

            async def del_cb(inter: discord.Interaction):
                await self._delete_panel(inter)

            del_btn.callback = del_cb
            container.add_item(discord.ui.ActionRow(del_btn))

        # Ticket-Einstellungen
        elif self.active_tab == 3:
            ac = int(self._guild_cfg.get("autoclose_hours", 0) or 0)
            ro = int(self._guild_cfg.get("reopen_hours", 0) or 0)
            lines = [
                "## Ticket‑Verhalten",
                "Verwalte Auto‑Close und Wiederöffnungsfrist serverweit.",
                "",
                "### Auto‑Close",
                f"Aktueller Wert: {('Deaktiviert' if ac <= 0 else format_native_value('autoclose_hours', ac))}",
                "Ändern: Button unten nutzen.",
                "",
                "### Wiederöffnungsfrist",
                f"Aktueller Wert: {('Deaktiviert' if ro <= 0 else format_native_value('reopen_hours', ro))}",
                "Ändern: Button unten nutzen.",
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

            btn_auto = discord.ui.Button(label="Auto‑Close setzen", style=discord.ButtonStyle.secondary, emoji="⏱️", custom_id=self._cid("tab3_auto"))
            btn_reopen = discord.ui.Button(label="Wiederöffnungsfrist setzen", style=discord.ButtonStyle.secondary, emoji="🔁", custom_id=self._cid("tab3_reopen"))

            class _ValueModal(discord.ui.Modal, title="Wert setzen"):
                def __init__(self, key: str):
                    super().__init__()
                    self.key = key
                    self.value = discord.ui.TextInput(label="Wert (Ganzzahl)", required=True)
                    self.add_item(self.value)
                async def on_submit(self, inter: discord.Interaction):
                    try:
                        val = int(str(self.value.value))
                    except Exception:
                        return await inter.response.send_message("Ungültiger Wert.", ephemeral=True)
                    try:
                        await set_guild_config(self.bot.pool, self.guild.id, **{self.key: val})  # type: ignore[attr-defined]
                    except Exception:
                        return await inter.response.send_message("Speichern fehlgeschlagen.", ephemeral=True)
                    await inter.response.send_message("<:Astra_accept:1141303821176422460> Gespeichert.", ephemeral=True)

            async def auto_cb(inter):
                await inter.response.send_modal(_ValueModal("autoclose_hours"))

            async def reopen_cb(inter):
                await inter.response.send_modal(_ValueModal("reopen_hours"))

            btn_auto.callback = auto_cb
            btn_reopen.callback = reopen_cb
            container.add_item(discord.ui.ActionRow(btn_auto, btn_reopen))

        # Erinnerungen
        elif self.active_tab == 4:
            rem = int(self._guild_cfg.get("remind_minutes", 0) or 0)
            thr = int(self._guild_cfg.get("ping_throttle_minutes", 0) or 0)
            lines = [
                "## Erinnerungen",
                "Konfiguriere Reminder und Ping‑Throttle serverweit.",
                "",
                "### Reminder",
                f"Aktueller Wert: {('Deaktiviert' if rem <= 0 else format_native_value('remind_minutes', rem))}",
                "Ändern: Button unten nutzen.",
                "",
                "### Ping‑Throttle",
                f"Aktueller Wert: {('Deaktiviert' if thr <= 0 else format_native_value('ping_throttle_minutes', thr))}",
                "Ändern: Button unten nutzen.",
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))
            btn_rem = discord.ui.Button(label="Reminder setzen (Minuten)", style=discord.ButtonStyle.secondary, emoji="🔔", custom_id=self._cid("tab4_rem"))
            btn_ping = discord.ui.Button(label="Ping‑Throttle (Minuten)", style=discord.ButtonStyle.secondary, emoji="📵", custom_id=self._cid("tab4_ping"))

            class _ValueModal2(discord.ui.Modal, title="Wert setzen"):
                def __init__(self, key: str):
                    super().__init__()
                    self.key = key
                    self.value = discord.ui.TextInput(label="Wert (Ganzzahl)", required=True)
                    self.add_item(self.value)
                async def on_submit(self, inter: discord.Interaction):
                    try:
                        val = int(str(self.value.value))
                    except Exception:
                        return await inter.response.send_message("Ungültiger Wert.", ephemeral=True)
                    try:
                        await set_guild_config(self.bot.pool, self.guild.id, **{self.key: val})  # type: ignore[attr-defined]
                    except Exception:
                        return await inter.response.send_message("Speichern fehlgeschlagen.", ephemeral=True)
                    await inter.response.send_message("<:Astra_accept:1141303821176422460> Gespeichert.", ephemeral=True)

            btn_rem.callback = lambda inter: inter.response.send_modal(_ValueModal2("remind_minutes"))
            btn_ping.callback = lambda inter: inter.response.send_modal(_ValueModal2("ping_throttle_minutes"))
            container.add_item(discord.ui.ActionRow(btn_rem, btn_ping))

        # Protokollierung
        elif self.active_tab == 5:
            container.add_item(discord.ui.TextDisplay("## Ticket‑Protokollierung"))
            # Aktuellen Log-Kanal anzeigen (aus Cache, vor Build asynchron geladen)
            log_ch_id = self._log_channel_id
            container.add_item(discord.ui.TextDisplay(f"Aktueller Log‑Kanal: {('<#'+str(log_ch_id)+'>') if log_ch_id else '—'}"))

            set_sel = discord.ui.ChannelSelect(custom_id=self._cid("tab5_log_sel"), channel_types=[discord.ChannelType.text], placeholder="Log‑Kanal wählen", min_values=0, max_values=1)

            async def set_log_cb(inter: discord.Interaction):
                ch = set_sel.values[0] if set_sel.values else None
                if ch is None:
                    # deaktivieren
                    try:
                        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                            async with conn.cursor() as cur:
                                await cur.execute("DELETE FROM ticketlog WHERE guildID=%s AND (panel_key IS NULL OR panel_key='')", (self.guild.id,))
                    except Exception:
                        return await inter.response.send_message("Fehler beim Deaktivieren.", ephemeral=True)
                    await inter.response.send_message("<:Astra_accept:1141303821176422460> Logging deaktiviert.", ephemeral=True)
                    return
                if not isinstance(ch, discord.TextChannel):
                    return await inter.response.send_message("Bitte Textkanal wählen.", ephemeral=True)
                try:
                    async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                        async with conn.cursor() as cur:
                            await cur.execute("REPLACE INTO ticketlog (guildID, channelID) VALUES (%s,%s)", (self.guild.id, ch.id))
                except Exception:
                    return await inter.response.send_message("Speichern fehlgeschlagen.", ephemeral=True)
                await inter.response.send_message("<:Astra_accept:1141303821176422460> Log‑Kanal aktualisiert.", ephemeral=True)

            set_sel.callback = set_log_cb
            # Select (in ActionRow) gehört in den Container
            container.add_item(discord.ui.ActionRow(set_sel))

        # Footer / Close
        # Eindeutige ID basierend auf Namespace
        close_btn = discord.ui.Button(label="Schließen", style=discord.ButtonStyle.danger, emoji="✖", custom_id=self._cid("close_final"))

        async def close_cb(inter: discord.Interaction):
            await inter.response.defer()
            try:
                await inter.delete_original_response()
            except Exception:
                pass

        close_btn.callback = close_cb
        container.add_item(discord.ui.ActionRow(close_btn))

        # Sicherheitsprüfung: Alle interaktiven Komponenten auf doppelte custom_id prüfen
        cids = []
        for item in container.children:
            if isinstance(item, discord.ui.ActionRow):
                for sub in item.children:
                    if hasattr(sub, "custom_id") and sub.custom_id:
                        cids.append(sub.custom_id)
            elif hasattr(item, "custom_id") and item.custom_id:
                cids.append(item.custom_id)
        
        dupes = [cid for cid in cids if cids.count(cid) > 1]
        if dupes:
            logging.getLogger("astra.ticket").error(f"Duplicate custom_id detected in ConfigCenterView: {set(dupes)}")

        self.add_item(container)


# =========================================================
#                 ZENTRALE LÖSCHLOGIK
# =========================================================

async def delete_panel_completely(bot: commands.Bot, guild_id: int, panel_key: str) -> dict:
    """Löscht ein Ticket-Panel und alle zugehörigen Ressourcen.
    
    Aktion:
    1. Panel-Nachricht löschen
    2. Panel-Eintrag aus DB löschen
    3. Alle Ticket-Channels dieses Panels löschen
    4. Alle DB-Einträge der Tickets löschen
    """
    guild = bot.get_guild(int(guild_id))
    if not guild:
        raise RuntimeError("Guild not found")

    async with bot.pool.acquire() as conn: # type: ignore[attr-defined]
        async with conn.cursor() as cur:
            # 1) Panel-Daten holen
            await cur.execute("SELECT channelID, panelMsgID FROM ticketsystem WHERE guildID=%s AND panel_key=%s", (guild.id, panel_key))
            panel_row = await cur.fetchone()
            if not panel_row:
                raise RuntimeError("Panel not found")
            
            p_chan_id, p_msg_id = panel_row
            
            # 2) Tickets dieses Panels holen
            await cur.execute("SELECT channelID FROM ticketsystem_channels WHERE guildID=%s AND panel_key=%s", (guild.id, panel_key))
            ticket_rows = await cur.fetchall()
            ticket_chan_ids = [int(r[0]) for r in ticket_rows]

    results = {
        "panel_msg": "not_attempted",
        "tickets_deleted": 0,
        "tickets_failed": 0,
        "db_rows_deleted": 0
    }

    # A) Panel-Nachricht löschen
    if p_chan_id and p_msg_id:
        try:
            p_chan = guild.get_channel(int(p_chan_id)) or await guild.fetch_channel(int(p_chan_id))
            if isinstance(p_chan, discord.TextChannel):
                msg = await p_chan.fetch_message(int(p_msg_id))
                await msg.delete()
                results["panel_msg"] = "deleted"
        except discord.NotFound:
            results["panel_msg"] = "already_gone"
        except Exception as e:
            results["panel_msg"] = f"error: {e}"

    # B) Ticket-Channels löschen
    for t_id in ticket_chan_ids:
        try:
            t_chan = guild.get_channel(t_id) or await guild.fetch_channel(t_id)
            if t_chan:
                # Nachrichten löschen (Bulk wenn möglich)
                try:
                    await t_chan.purge(limit=None)
                except Exception:
                    pass
                await t_chan.delete(reason=f"Ticket-Panel {panel_key} gelöscht")
                results["tickets_deleted"] += 1
        except discord.NotFound:
            results["tickets_deleted"] += 1 # Zählt als weg
        except Exception:
            results["tickets_failed"] += 1

    # C) DB bereinigen
    async with bot.pool.acquire() as conn: # type: ignore[attr-defined]
        async with conn.cursor() as cur:
            # Tickets löschen
            await cur.execute("DELETE FROM ticketsystem_channels WHERE guildID=%s AND panel_key=%s", (guild.id, panel_key))
            results["db_rows_deleted"] += cur.rowcount
            
            # Auto-close state
            if ticket_chan_ids:
                placeholders = ', '.join(['%s'] * len(ticket_chan_ids))
                await cur.execute(f"DELETE FROM ticket_autoclose_state WHERE channelID IN ({placeholders})", tuple(ticket_chan_ids))
            
            # Panel löschen
            await cur.execute("DELETE FROM ticketsystem WHERE guildID=%s AND panel_key=%s", (guild.id, panel_key))
            results["db_rows_deleted"] += cur.rowcount
        await conn.commit()

    return results

# =========================================================
#      PANELS ÜBERSICHT – Interaktive Anzeige (/ticket anzeigen)
# =========================================================

class PanelOverviewView(ui.LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, is_config_mode: bool = False):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.is_config_mode = is_config_mode
        self._panels: list[dict] = []
        self.selected_channel_id: Optional[int] = None
        self._guild_cfg: dict = {}
        self._log_channel_id: Optional[int] = None
        self._build()

    async def _load(self):
        panels: list[dict] = []
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ticketsystem'"
                )
                cols = [r[0] for r in await cur.fetchall()]
                has_key = "panel_key" in cols
                has_desc = "description" in cols
                has_msg_id = "panelMsgID" in cols

                q_cols = ["channelID", "thema"]
                if has_desc: q_cols.append("description")
                if has_key: q_cols.append("panel_key")
                if has_msg_id: q_cols.append("panelMsgID")
                q_cols.extend(["roleID", "categoryID"])

                await cur.execute(f"SELECT {', '.join(q_cols)} FROM ticketsystem WHERE guildID=%s", (self.guild.id,))
                rows = await cur.fetchall()
                col_map = {name: i for i, name in enumerate(q_cols)}

                for r in rows:
                    panels.append({
                        "channel_id": int(r[col_map["channelID"]]),
                        "thema": r[col_map["thema"]] or "",
                        "description": r[col_map["description"]] if has_desc else "",
                        "panel_key": str(r[col_map["panel_key"]]) if has_key and r[col_map["panel_key"]] else None,
                        "role_id": r[col_map["roleID"]],
                        "category_id": r[col_map["categoryID"]],
                        "panel_message_id": r[col_map["panelMsgID"]] if has_msg_id else None
                    })
        self._panels = panels
        if self.selected_channel_id is not None:
            if not any(int(p["channel_id"]) == int(self.selected_channel_id) for p in panels):
                self.selected_channel_id = None

        # Serverweite Einstellungen laden
        try:
            self._guild_cfg = await get_guild_config(self.bot.pool, self.guild.id) # type: ignore[attr-defined]
            async with self.bot.pool.acquire() as conn: # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute("SELECT channelID, COALESCE(status,1) FROM ticketlog WHERE guildID=%s AND panel_key IS NULL", (self.guild.id,))
                    row = await cur.fetchone()
                    self._log_channel_id = int(row[0]) if row and row[0] and (len(row)==1 or int(row[1])==1) else None
        except Exception:
            self._guild_cfg = {}
            self._log_channel_id = None

    def _label(self, p: dict) -> str:
        ch = self.guild.get_channel(int(p["channel_id"]))
        n = f"#{ch.name}" if isinstance(ch, discord.abc.GuildChannel) else f"#{p['channel_id']}"
        t = (p.get("thema") or "").strip()
        return f"{n} – {t}" if t else n

    def _build(self):
        self.clear_items()
        cont = discord.ui.Container(accent_color=get_current_colour().value)
        cont.add_item(discord.ui.TextDisplay("# Ticket‑System Verwaltung\nVerwalte deine Ticket‑Panels und serverweiten Einstellungen bequem an einem Ort."))
        
        # Sektion 1: Globale Einstellungen
        log_ch = self.guild.get_channel(self._log_channel_id) if self._log_channel_id else None
        cfg_lines = [
            "### ⚙️ Serverweite Einstellungen",
            f"**Log-Kanal:** {log_ch.mention if log_ch else '—'}",
            human_cfg(self._guild_cfg) if self._guild_cfg else "> Konfiguration konnte nicht geladen werden."
        ]
        cont.add_item(discord.ui.TextDisplay("\n".join(cfg_lines)))
        
        # Button zum Control-Center (allgemeine Einstellungen)
        async def global_cfg_cb(inter: discord.Interaction):
            v = ConfigCenterView(self.bot, inter.user, self.guild)
            await v.initialize(active_tab=3) # Direkt zu Tab 3 (Ticket-Einstellungen)
            await inter.response.edit_message(content=None, view=v)

        global_btn = discord.ui.Button(label="System-Einstellungen", style=discord.ButtonStyle.secondary, emoji="🔧", custom_id=f"ov_global_cfg_{self.guild.id}_{self.selected_channel_id or 0}")
        global_btn.callback = global_cfg_cb
        cont.add_item(discord.ui.ActionRow(global_btn))

        cont.add_item(discord.ui.Separator())
        cont.add_item(discord.ui.TextDisplay("### 🎫 Ticket‑Panels\nWähle ein Panel aus, um Details zu sehen oder es zu bearbeiten."))

        async def on_select(inter: discord.Interaction, s: discord.ui.Select):
            try:
                self.selected_channel_id = int(s.values[0])
            except Exception:
                self.selected_channel_id = None
            await self.refresh(inter)

        if self._panels:
            pid = self.selected_channel_id or 0
            opts = [discord.SelectOption(label=self._label(p)[:100], value=str(p["channel_id"]), default=(int(p["channel_id"]) == self.selected_channel_id)) for p in self._panels]
            sel = discord.ui.Select(custom_id=f"ov_panel_sel_{self.guild.id}_{pid}", placeholder="Panel wählen …", options=opts, min_values=1, max_values=1)
            async def _ov_on_select(inter: discord.Interaction, s=sel):
                await on_select(inter, s)
            sel.callback = _ov_on_select
            cont.add_item(discord.ui.ActionRow(sel))
        else:
            cont.add_item(discord.ui.TextDisplay("> Keine Panels vorhanden. Starte **/ticket setup**."))

        p = next((x for x in self._panels if int(x["channel_id"]) == int(self.selected_channel_id or 0)), None)
        if p:
            pid = p["channel_id"]
            cont.add_item(discord.ui.Separator())
            ch = self.guild.get_channel(int(p["channel_id"]))
            role = self.guild.get_role(p.get("role_id") or 0)
            cat = self.guild.get_channel(p.get("category_id") or 0)
            msg_id = p.get("panel_message_id")
            details = [
                f"**Panel-Key:** `{p.get('panel_key') or '—'}`",
                f"**Thema:** {p.get('thema') or '—'}",
                f"**Titel:** {p.get('thema') or '—'}",
                f"**Beschreibung:** {p.get('description') or '—'}",
                f"**Zielkanal:** {ch.mention if isinstance(ch, discord.abc.GuildChannel) else '#'+str(p['channel_id'])} (`{p['channel_id']}`)",
                f"**Support‑Rolle:** {role.mention if role else '—'} ({getattr(role,'id','—')})",
                f"**Kategorie:** {cat.name if isinstance(cat, discord.CategoryChannel) else '—'} ({getattr(cat,'id','—')})",
                f"**Status:** {'veröffentlicht' if msg_id else 'nicht veröffentlicht'}",
                f"**Message‑ID:** {msg_id or '—'}",
            ]
            cont.add_item(discord.ui.TextDisplay("\n".join(details)))

            # Aktionen
            # Wir verwenden hier KEINE custom_id für Refresh/Manage, da diese dynamisch pro Panel geladen werden 
            # ODER wir stellen sicher, dass sie wirklich absolut eindeutig sind.
            # Da PanelOverviewView nur 1 Panel gleichzeitig anzeigt, ist Guild+Channel-ID sicher.
            # pid ist bereits oben definiert
            refresh_btn = discord.ui.Button(label="Status aktualisieren", style=discord.ButtonStyle.secondary, emoji="🔄", custom_id=f"ov_refresh_{self.guild.id}_{pid}")
            async def ref_cb(inter: discord.Interaction):
                await self.refresh(inter)

            refresh_btn.callback = ref_cb

            if self.is_config_mode:
                manage_btn = discord.ui.Button(label="Panel verwalten", style=discord.ButtonStyle.primary, emoji="⚙️", custom_id=f"ov_manage_{self.guild.id}_{pid}")

                async def manage_cb(inter: discord.Interaction):
                    v = ConfigCenterView(self.bot, inter.user, self.guild)
                    await v.initialize(selected_channel_id=int(p["channel_id"]), active_tab=1)
                    await inter.response.edit_message(content=None, view=v)

                manage_btn.callback = manage_cb
                cont.add_item(discord.ui.ActionRow(refresh_btn, manage_btn))
            else:
                cont.add_item(discord.ui.ActionRow(refresh_btn))

        close = discord.ui.Button(label="Schließen", style=discord.ButtonStyle.danger, custom_id=f"ov_close_{self.guild.id}_{self.selected_channel_id or 0}")
        async def _ov_close(inter: discord.Interaction):
            await inter.response.defer()
            try:
                await inter.delete_original_response()
            except Exception:
                pass
        close.callback = _ov_close
        cont.add_item(discord.ui.ActionRow(close))
        self.add_item(cont)

    async def refresh(self, interaction: discord.Interaction):
        await self._load()
        self._build()
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=None, view=self)
            else:
                await interaction.response.edit_message(content=None, view=self)
        except discord.NotFound:
            pass


# =========================================================
#                  IN-TICKET VIEWS (CLAIM/CLOSE)
# =========================================================

class ReopenView(discord.ui.View):
    """Button im Log, um innerhalb X Stunden das Ticket neu zu öffnen."""
    def __init__(self, bot: commands.Bot, guild_id: int, opener_id: int, thema: str, category_id: int, role_id: int, expires_ts: int, panel_key: Optional[str] = None):
        super().__init__(timeout=None)  # <-- statt dynamischem Timeout
        self.bot = bot
        self.guild_id = guild_id
        self.opener_id = opener_id
        self.thema = thema
        self.category_id = category_id
        self.role_id = role_id
        self.expires_ts = expires_ts
        self.panel_key = panel_key

    @discord.ui.button(label="Ticket erneut öffnen", style=discord.ButtonStyle.green, emoji="🔁", custom_id="ticket:reopen")
    async def reopen(self, interaction: discord.Interaction, _button: discord.ui.Button):
        now = int(discord.utils.utcnow().timestamp())
        if now > self.expires_ts:
            return await interaction.response.send_message("Reopen abgelaufen.", ephemeral=True)

        guild = interaction.client.get_guild(self.guild_id)
        if not guild:
            return await interaction.response.send_message("Guild nicht gefunden.", ephemeral=True)

        opener = guild.get_member(self.opener_id) or interaction.client.get_user(self.opener_id)

        if opener is None:
            opener = await interaction.client.fetch_user(self.opener_id)
        category = guild.get_channel(self.category_id)
        role = guild.get_role(self.role_id)
        if not isinstance(category, discord.CategoryChannel):
            return await interaction.response.send_message("Kategorie existiert nicht mehr.", ephemeral=True)

        # Channel erstellen
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        }
        if opener:
            overwrites[opener] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        new_channel = await guild.create_text_channel(
            name=f"ticket-{sanitize_filename(opener.name if opener else 'user')}",
            category=category,
            overwrites=overwrites,
            topic=str(self.opener_id),
            reason="Ticket reopen",
        )

        # Begrüßungs-Embed
        e = mk_embed(
            title=f"Ticket von {fmt_user(opener) if opener else 'User'}",
            description=f"Ticket wurde erneut geöffnet. Bitte schildere dein Anliegen erneut.",
            color=ASTRA_BLUE,
        )
        e.add_field(name="Thema", value=self.thema or "—")
        e.add_field(name="Geclaimed von", value="Nicht geclaimed")
        msg = await new_channel.send(f"{role.mention if role else ''} {opener.mention if opener else ''}".strip(), embed=e, view=TicketButtons(self.bot))

        # DB anlegen
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO ticketsystem_channels(guildID, channelID, msgID, opened, claimed, closed, time, panel_key) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                    (guild.id, new_channel.id, msg.id, self.opener_id, "Not Set", "Not Set", discord.utils.format_dt(new_channel.created_at, "F"), self.panel_key),
                )

        await interaction.response.send_message(f"<:Astra_accept:1141303821176422460> Das folgende Ticket: {new_channel.mention} wurde wieder geöffnet.", ephemeral=True)
        return None


class TicketButtons(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Schließen", style=discord.ButtonStyle.red, emoji="<:Astra_locked:1141824745243942912>", custom_id="ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, _button: discord.Button):
        channel: discord.TextChannel = interaction.channel  # type: ignore
        guild = interaction.guild
        user = interaction.user

        # Support-Rolle für diese Kategorie
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT roleID, thema FROM ticketsystem WHERE categoryID=%s", (channel.category.id,))
                row = await cur.fetchone()
        if not row:
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Dieses Ticket ist keinem Panel zugeordnet.", ephemeral=True)
        role_id, thema = int(row[0]), row[1]
        role = guild.get_role(role_id)
        if role not in user.roles:
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Nur Mitglieder mit der Support-Rolle dürfen Tickets schließen.", ephemeral=True)

        # Grund per Modal
        class CloseReason(discord.ui.Modal, title="Ticket schließen"):
            reason = discord.ui.TextInput(label="Schließ-Grund (optional)", style=discord.TextStyle.paragraph, required=False, max_length=500)
            async def on_submit(self, inter: discord.Interaction):
                await self._do_close(inter, str(self.reason.value))

            async def _do_close(self, inter: discord.Interaction, reason_text: str):
                # ---------------- DB-Infos laden & schließen markieren ----------------
                async with inter.client.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "SELECT msgID, opened, claimed, time, panel_key FROM ticketsystem_channels WHERE channelID=%s",
                            (channel.id,),
                        )
                        row2 = await cur.fetchone()
                        if not row2:
                            return await inter.response.send_message("Interner Fehler (kein DB-Eintrag).",
                                                                     ephemeral=True)

                        msg_id, opened_id, claimed, time_open, p_key = row2
                        await cur.execute(
                            "UPDATE ticketsystem_channels SET closed=%s WHERE channelID=%s",
                            (inter.user.id, channel.id),
                        )

                        # Log-Kanal holen (kann None sein) inkl. Status
                        await cur.execute("SELECT channelID, COALESCE(status,1) FROM ticketlog WHERE guildID=%s", (guild.id,))
                        logrow = await cur.fetchone()

                opener = guild.get_member(int(opened_id)) or interaction.client.get_user(int(opened_id))

                if opener is None:
                    opener = await interaction.client.fetch_user(int(opened_id))
                claimer = None if claimed == "Not Set" else inter.client.get_user(int(claimed))
                closer = inter.user

                # ---------------- Transkript (nur .log, hübsch & robust) ----------------
                txt_name = f"{channel.id}.log"

                def _clean_mentions(raw: str, msg: discord.Message) -> str:
                    if not raw:
                        return ""
                    # User-Mentions -> @Displayname
                    for u in msg.mentions:
                        raw = raw.replace(f"<@{u.id}>", f"@{u.display_name}")
                        raw = raw.replace(f"<@!{u.id}>", f"@{u.display_name}")
                    # Rollen-Mentions -> @Rollenname
                    for r in msg.role_mentions:
                        raw = raw.replace(f"<@&{r.id}>", f"@{r.name}")
                    # Kanal-Mentions -> #kanalname
                    for ch_ in msg.channel_mentions:
                        raw = raw.replace(f"<#{ch_.id}>", f"#{ch_.name}")
                    return raw

                header_lines = [
                    "====================  TICKET TRANSKRIPT  ====================",
                    f"Ticket: {channel.name}  (ID: {channel.id})",
                    f"Server: {guild.name}  (ID: {guild.id})",
                    f"Erstellt: {channel.created_at.strftime('%d.%m.%Y %H:%M:%S UTC')}",
                    "",
                    f"Geöffnet von: {fmt_user(opener)} (ID: {opener.id})" if opener else "Geöffnet von: Unbekannt",
                    f"Geclaimed von: {fmt_user(claimer)} (ID: {claimer.id})" if claimer else "Geclaimed von: Keiner",
                    f"Geschlossen von: {fmt_user(closer)} (ID: {closer.id})",
                ]
                final_reason = reason_text.strip() or "Kein Grund angegeben"
                header_lines.append(f"Schließ-Grund: {final_reason}")
                header_lines += [
                    "============================================================",
                    "",
                ]

                txt_buf = io.StringIO()
                txt_buf.write("\n".join(header_lines))

                msg_count = 0
                attach_count = 0

                async for msg in channel.history(limit=None, oldest_first=True):
                    msg_count += 1
                    ts = msg.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')
                    author = f"{fmt_user(msg.author)} (ID: {msg.author.id})"

                    content = _clean_mentions(msg.content or "", msg)
                    content_to_write = content if content.strip() else "—"

                    txt_buf.write(f"[{ts}] {author}\n")
                    txt_buf.write(content_to_write + "\n")

                    if msg.attachments:
                        for a in msg.attachments:
                            attach_count += 1
                            txt_buf.write(f"  [Anhang] {a.filename}: {a.url}\n")

                    txt_buf.write("-" * 60 + "\n")

                txt_buf.write(
                    f"\nNachrichten insgesamt: {msg_count} | Anhänge: {attach_count}\n"
                    "======================  ENDE TRANSKRIPT  ======================\n"
                )
                txt_bytes = io.BytesIO(txt_buf.getvalue().encode("utf-8"))

                # ---------------- Log-Embed (ohne „Thema“-Feld) + Reopen ----------------
                if logrow and (len(logrow) == 1 or int(logrow[1]) == 1) and logrow[0]:
                    log_channel = inter.client.get_channel(int(logrow[0]))
                    emb = mk_embed(
                        title="Ticket geschlossen",
                        description=f"Transkript für `{channel.name}`",
                        color=ASTRA_BLUE,
                    )
                    if opener:
                        emb.add_field(name="Geöffnet von", value=opener.mention, inline=False)
                    emb.add_field(name="Geschlossen von", value=closer.mention, inline=False)
                    emb.add_field(
                        name="Geclaimed von",
                        value=(claimer.mention if claimer else "Nicht geclaimed"),
                        inline=False,
                    )
                    emb.add_field(name="Geöffnet am", value=time_open, inline=False)
                    if reason_text:
                        emb.add_field(name="Grund", value=reason_text, inline=False)

                    cfg = await get_guild_config(inter.client.pool, guild.id)
                    expires_ts = int(discord.utils.utcnow().timestamp()) + int(cfg.get("reopen_hours", 24)) * 3600

                    await log_channel.send(
                        embed=emb,
                        files=[discord.File(fp=txt_bytes, filename=txt_name, description="Text-Transkript")],
                        view=ReopenView(
                            inter.client,
                            guild.id,
                            int(opened_id),
                            thema,  # Thema bleibt nur für Reopen-Context erhalten, NICHT im Embed anzeigen
                            channel.category.id,
                            role_id,
                            expires_ts,
                            panel_key=p_key,
                        ),
                    )

                # ---------------- Channel schließen & DB säubern ----------------
                await inter.response.send_message("Das Ticket wird in **5 Sekunden** geschlossen …")
                await asyncio.sleep(5)
                try:
                    await channel.delete()
                finally:
                    async with inter.client.pool.acquire() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "DELETE FROM ticketsystem_channels WHERE channelID=%s AND guildID=%s",
                                (channel.id, guild.id),
                            )
                            await cur.execute(
                                "DELETE FROM ticket_autoclose_state WHERE channelID=%s",
                                (channel.id,),
                            )

        await interaction.response.send_modal(CloseReason())
        return None

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.green, emoji="<:Astra_user2:1141303942324699206>", custom_id="ticket:claim")
    async def claim(self, interaction: discord.Interaction, button: discord.Button):
        channel: discord.TextChannel = interaction.channel  # type: ignore
        guild = interaction.guild
        member = interaction.user

        # Support-Rolle check
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT roleID, thema FROM ticketsystem WHERE categoryID=%s", (channel.category.id,))
                row = await cur.fetchone()
        if not row:
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Dieses Ticket ist keinem Panel zugeordnet.", ephemeral=True)

        role_id, thematext = int(row[0]), row[1]
        role = guild.get_role(role_id)
        if role not in member.roles:
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Nur Mitglieder mit der Support-Rolle dürfen Tickets claimen.", ephemeral=True)

        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT msgID, opened FROM ticketsystem_channels WHERE channelID=%s", (channel.id,))
                row2 = await cur.fetchone()
                if not row2:
                    return await interaction.response.send_message("<:Astra_x:1141303954555289600> Interner Fehler (kein DB-Eintrag).", ephemeral=True)
                msg_id, opened_id = row2
                await cur.execute("UPDATE ticketsystem_channels SET claimed=%s WHERE channelID=%s", (member.id, channel.id))

        msg = await channel.fetch_message(int(msg_id))
        opener = guild.get_member(int(opened_id)) or interaction.client.get_user(int(opened_id))

        if opener is None:
            opener = await interaction.client.fetch_user(int(opened_id))

        # Schönes Embed + Button lokal deaktivieren
        embed = mk_embed(
            title=f"Ticket von {opener.name}",
            description=f"Hallo {opener.mention}!\n{member.mention} wird sich nun um dein Anliegen kümmern. Bitte beschreibe kurz dein Problem.",
            color=ASTRA_BLUE,
        )
        embed.set_author(name=str(opener), icon_url=opener.display_avatar.url)
        embed.add_field(name="Thema", value=thematext or "—")
        embed.add_field(name="Geclaimed von", value=member.mention)

        button.disabled = True
        await msg.edit(embed=embed, view=self)

        # Bonus: Channel-Rename
        try:
            new_name = f"ticket-claimed-{sanitize_filename(member.name)}".lower()
            await channel.edit(name=new_name, reason="Ticket geclaimed")
        except Exception:
            pass

        await interaction.response.send_message(f"{member.mention} hat das Ticket geclaimed.", suppress_embeds=True)

# =========================================================
#                      PANEL VIEW
# =========================================================

class TicketOpenView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Ticket öffnen", style=discord.ButtonStyle.green, emoji="<:Astra_ticket:1141833836204937347>", custom_id="ticket_panel:open")
    async def open_ticket(self, interaction: discord.Interaction, _button: discord.Button):
        guild = interaction.guild
        user = interaction.user
        panel_channel: discord.TextChannel = interaction.channel  # type: ignore

        # Panel-Config
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT categoryID, thema, roleID, panel_key FROM ticketsystem WHERE channelID=%s", (panel_channel.id,))
                row = await cur.fetchone()
        if not row:
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Für diesen Kanal ist kein Ticket-Panel hinterlegt.", ephemeral=True)

        category_id, thema, role_id, panel_key = int(row[0]), row[1], int(row[2]), row[3]
        category = guild.get_channel(category_id)
        role = guild.get_role(role_id)
        if not isinstance(category, discord.CategoryChannel):
            return await interaction.response.send_message("<:Astra_x:1141303954555289600> Die hinterlegte Ticket-Kategorie existiert nicht mehr.", ephemeral=True)

        # Schon ein Ticket?
        for ch in category.text_channels:
            if ch.topic == str(user.id):
                return await interaction.response.send_message("<:Astra_x:1141303954555289600> Du hast bereits ein offenes Ticket in dieser Kategorie.", ephemeral=True)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        }
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        new_channel = await guild.create_text_channel(
            name=f"ticket-{sanitize_filename(user.name)}".lower(),
            category=category,
            overwrites=overwrites,
            topic=str(user.id),
            reason="Ticket eröffnet",
        )

        e = mk_embed(
            title=f"Ticket von {user.name}",
            description=f"Hallo {user.mention}! Ein Teammitglied meldet sich gleich. "
                        f"Bitte beschreibe in der Zwischenzeit dein Anliegen.",
            color=ASTRA_BLUE,
        )
        e.set_author(name=str(user), icon_url=user.display_avatar.url)
        e.add_field(name="Thema", value=thema or "—")
        e.add_field(name="Geclaimed von", value="Nicht geclaimed")

        msg = await new_channel.send(
            f"{role.mention if role else ''} {user.mention}".strip(),  # Ping nur beim Erstellen
            embed=e,
            view=TicketButtons(self.bot)
        )

        # DB
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO ticketsystem_channels(guildID, channelID, msgID, opened, claimed, closed, time, panel_key) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                    (guild.id, new_channel.id, msg.id, user.id, "Not Set", "Not Set", discord.utils.format_dt(new_channel.created_at, "F"), panel_key),
                )

        await interaction.response.send_message(f"<:Astra_accept:1141303821176422460> Dein Ticket wurde erstellt: {new_channel.mention}", ephemeral=True)
        return None


# =========================================================
#                     SLASH COMMANDS
# =========================================================

@app_commands.guild_only()
class Ticket(app_commands.Group):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        super().__init__(name="ticket", description="Alles rund ums Ticketsystem.")

    @app_commands.command(name="setup", description="Starte den Setup-Wizard für ein Ticket-Panel.")
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    async def ticket_setup(self, interaction: discord.Interaction):
        view = SetupWizardView(self.bot, interaction.user)

        await interaction.response.send_message(
            view=view,
            ephemeral=True  # wichtig → nur der User sieht den Wizard
        )

    # Panels auflisten und verwalten
    @app_commands.command(name="anzeigen", description="Öffnet die Ticket-Verwaltung für Panels und Einstellungen.")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    async def ticket_list(self, interaction: discord.Interaction):
        view = PanelOverviewView(self.bot, interaction.guild, is_config_mode=False)
        await view._load()
        view._build()
        await interaction.response.send_message(view=view, ephemeral=True)
        return None

    # Panel löschen
    @app_commands.command(name="löschen", description="Lösche ein Ticket-Panel und alle zugehörigen Tickets.")
    @app_commands.describe(panel_key="Der eindeutige Key des Panels (siehe /ticket anzeigen)")
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.checks.cooldown(1, 10, key=lambda i: (i.guild_id, i.user.id))
    async def ticket_delete(self, interaction: discord.Interaction, panel_key: str):
        # 1) Panel finden
        async with self.bot.pool.acquire() as conn: # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT thema, channelID FROM ticketsystem WHERE guildID=%s AND panel_key=%s", (interaction.guild.id, panel_key))
                row = await cur.fetchone()
        
        if not row:
            return await interaction.response.send_message(f"<:Astra_x:1141303954555289600> Kein Panel mit dem Key `{panel_key}` gefunden.", ephemeral=True)
        
        thema, ch_id = row
        
        # 2) Ticket-Anzahl ermitteln
        async with self.bot.pool.acquire() as conn: # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                await cur.execute("SELECT COUNT(*) FROM ticketsystem_channels WHERE guildID=%s AND panel_key=%s", (interaction.guild.id, panel_key))
                t_count = (await cur.fetchone())[0]

        # 3) Bestätigung
        class ConfirmDelete(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=30)
                self.value = None
            @discord.ui.button(label="Endgültig löschen", style=discord.ButtonStyle.danger)
            async def confirm(self, inter: discord.Interaction, _: discord.ui.Button):
                self.value = True
                await inter.response.defer()
                self.stop()
            @discord.ui.button(label="Abbrechen", style=discord.ButtonStyle.secondary)
            async def cancel(self, inter: discord.Interaction, _: discord.ui.Button):
                self.value = False
                await inter.response.defer()
                self.stop()

        view = ConfirmDelete()
        await interaction.response.send_message(
            f"### ⚠️ Panel löschen?\n"
            f"Möchtest du das Panel **{thema}** (`{panel_key}`) wirklich löschen?\n\n"
            f"**Folgende Ressourcen werden unwiderruflich gelöscht:**\n"
            f"- Die Panel-Nachricht in <#{ch_id}>\n"
            f"- **{t_count}** zugehörige Ticket-Channels und deren Nachrichten\n"
            f"- Alle Datenbank-Einträge zu diesem Panel und seinen Tickets\n\n"
            f"*Der Kanal <#{ch_id}> selbst bleibt bestehen.*",
            view=view,
            ephemeral=True
        )
        
        await view.wait()
        if not view.value:
            return await interaction.edit_original_response(content="Löschvorgang abgebrochen.", view=None)

        await interaction.edit_original_response(content="⌛ Löschvorgang läuft, bitte warten...", view=None)
        
        try:
            res = await delete_panel_completely(self.bot, interaction.guild.id, panel_key)
            msg = (f"<:Astra_accept:1141303821176422460> **Panel erfolgreich gelöscht.**\n"
                   f"- Tickets gelöscht: {res['tickets_deleted']}\n"
                   f"- DB-Einträge entfernt: {res['db_rows_deleted']}")
            await interaction.edit_original_response(content=msg)
        except Exception as e:
            await interaction.edit_original_response(content=f"<:Astra_x:1141303954555289600> Fehler beim Löschen: {e}")

    # Ticket-Log konfigurieren (Gruppen-Subcommand: /ticket log)
    @app_commands.command(name="log", description="Ticket-Log hinzufügen/ändern und ein-/ausschalten.")
    @app_commands.describe(argument="Einschalten (mit Kanal) oder Ausschalten.", channel="Log-Kanal (bei Einschalten erforderlich)")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def ticketlog(self, interaction: discord.Interaction, argument: Literal["Einschalten", "Ausschalten", "Hinzufügen", "Ändern"], channel: Optional[discord.TextChannel] = None):
        async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
            async with conn.cursor() as cur:
                enable_alias = argument in ("Einschalten", "Hinzufügen", "Ändern")
                if enable_alias:
                    if not channel:
                        return await interaction.response.send_message("<:Astra_x:1141303954555289600> Bitte gib einen Log-Kanal an.", ephemeral=True)
                    # Upsert: vorhandenen serverweiten Eintrag (panel_key NULL) entfernen und neu anlegen, Status=1
                    await cur.execute("DELETE FROM ticketlog WHERE guildID=%s AND panel_key IS NULL", (interaction.guild.id,))
                    await cur.execute(
                        "INSERT INTO ticketlog (guildID, channelID, status, panel_key) VALUES (%s, %s, %s, NULL)",
                        (interaction.guild.id, channel.id, 1),
                    )
                    await interaction.response.send_message(f"<:Astra_accept:1141303821176422460> Ticket-Log aktiviert in {channel.mention}.", ephemeral=True)
                    return None
                else:
                    # Ausschalten: Status=0 setzen und Kanal leeren; wenn kein Eintrag existiert, einen deaktivierten schreiben
                    await cur.execute(
                        "UPDATE ticketlog SET status=0, channelID=NULL WHERE guildID=%s AND panel_key IS NULL",
                        (interaction.guild.id,)
                    )
                    if cur.rowcount == 0:
                        await cur.execute(
                            "INSERT INTO ticketlog (guildID, channelID, status, panel_key) VALUES (%s, NULL, %s, NULL)",
                            (interaction.guild.id, 0),
                        )
                    await interaction.response.send_message("<:Astra_accept:1141303821176422460> Ticket-Log deaktiviert.", ephemeral=True)
                    return None

    # Alias für /ticket anzeigen
    @app_commands.command(name="config", description="Alias für /ticket anzeigen (Ticket-Verwaltung).")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ticket_config(self, interaction: discord.Interaction):
        view = PanelOverviewView(self.bot, interaction.guild, is_config_mode=True)
        await view._load()
        view._build()
        await interaction.response.send_message(view=view, ephemeral=True)
        return None


# =========================================================
#                         COG
# =========================================================

class TicketCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.autoclose_task.start()

    # Top-Level Slash Command: /ticketlog (Alias zu /ticket log)
    @app_commands.command(name="ticketlog", description="Ticket-Log hinzufügen/ändern und ein-/ausschalten (Alias zu /ticket log).")
    @app_commands.describe(argument="Einschalten (mit Kanal) oder Ausschalten.", channel="Log-Kanal (bei Einschalten erforderlich)")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def ticketlog_top(self, interaction: discord.Interaction, argument: Literal["Einschalten", "Ausschalten", "Hinzufügen", "Ändern"], channel: Optional[discord.TextChannel] = None):
        # Delegiere an die Gruppen-Implementierung
        group = Ticket(self.bot)
        await group.ticketlog(interaction, argument, channel)

    @commands.Cog.listener()
    async def on_ready(self):
        # Persistente Views (alle relevanten Buttons dauerhaft verfügbar machen)
        self.bot.add_view(TicketOpenView(self.bot))  # 🎫 Ticket öffnen
        self.bot.add_view(TicketButtons(self.bot))  # 🔒 Claim / Schließen

        # Für ReopenView brauchen wir keine festen Parameter, daher Dummy mit None
        # Discord ignoriert die Parameter beim Registrieren, solange die custom_ids gleich bleiben
        self.bot.add_view(
            ReopenView(
                self.bot,
                guild_id=0,
                opener_id=0,
                thema="",
                category_id=0,
                role_id=0,
                expires_ts=int(discord.utils.utcnow().timestamp()) + 3600,
                panel_key=None
            )
        )

    # ---------------- AUTO-CLOSE & REMINDER ----------------

    @tasks.loop(minutes=5)
    async def autoclose_task(self):
        await self.bot.wait_until_ready()
        try:
            async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                async with conn.cursor() as cur:
                    await cur.execute("SELECT guildID, channelID FROM ticketsystem_channels")
                    rows = await cur.fetchall()
        except Exception as e:
            logging.exception(f"[TicketCog] Fehler beim Laden der Ticketsystem-Channels: {e}")
            return

        for guild_id, channel_id in rows:
            try:
                g_id = int(guild_id)
                guild = self.bot.get_guild(g_id)
                if not guild:
                    continue
                ch = guild.get_channel(int(channel_id))
                if not isinstance(ch, discord.TextChannel):
                    continue

                cfg = await get_guild_config(self.bot.pool, guild.id)  # type: ignore[attr-defined]
                autoclose_h = int(cfg.get("autoclose_hours", 0))
                remind_m = int(cfg.get("remind_minutes", 0))

                if autoclose_h <= 0 and remind_m <= 0:
                    continue

                try:
                    last_msg = await ch.fetch_message(ch.last_message_id) if ch.last_message_id else None
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    last_msg = None

                last_time = last_msg.created_at if last_msg else ch.created_at
                delta = discord.utils.utcnow() - last_time

                # Reminder?
                if remind_m > 0 and delta.total_seconds() > remind_m * 60:
                    # Check if reminded already
                    async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                        async with conn.cursor() as cur:
                            await cur.execute("SELECT reminded FROM ticket_autoclose_state WHERE channelID=%s", (ch.id,))
                            r = await cur.fetchone()
                            if not r or r[0] == 0:
                                try:
                                    await ch.send("<:Astra_time:1141303932061233202> Erinnerung: Bitte gib uns ein Update, sonst wird dieses Ticket automatisch geschlossen.")
                                    await cur.execute("REPLACE INTO ticket_autoclose_state (channelID, reminded) VALUES (%s, %s)", (ch.id, 1))
                                except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                                    logging.warning(f"[TicketCog] Konnte Reminder in Channel {ch.id} (Guild {g_id}) nicht senden: {e}")

                # Auto-Close?
                if autoclose_h > 0 and delta.total_seconds() > autoclose_h * 3600:
                    # Simples Close ohne Log-Reopen (Task-Kontext) – ruft Button-Logik nicht erneut
                    try:
                        await ch.send("<:Astra_locked:1141824745243942912> Dieses Ticket wurde wegen Inaktivität geschlossen.")
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
                    try:
                        await ch.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
                    async with self.bot.pool.acquire() as conn:  # type: ignore[attr-defined]
                        async with conn.cursor() as cur:
                            await cur.execute("DELETE FROM ticketsystem_channels WHERE channelID=%s", (ch.id,))
                            await cur.execute("DELETE FROM ticket_autoclose_state WHERE channelID=%s", (ch.id,))
            except (discord.NotFound, discord.Forbidden) as e:
                logging.warning(f"[TicketCog] Nicht verfügbar / keine Rechte für Ticket {channel_id} (Guild {guild_id}): {e}")
            except discord.HTTPException as e:
                logging.warning(f"[TicketCog] Discord HTTP-Fehler bei Ticket {channel_id} (Guild {guild_id}): {e}")
            except Exception as e:
                logging.exception(f"[TicketCog] Unerwarteter Fehler in autoclose_task für Ticket {channel_id} (Guild {guild_id}): {e}")

    @autoclose_task.before_loop
    async def before_autoclose(self):
        await self.bot.wait_until_ready()

    @autoclose_task.error
    async def autoclose_task_error(self, error: Exception):
        logging.error(f"[TicketCog] Unerwarteter Fehler im Task autoclose_task: {error}", exc_info=error)

# =========================================================
#                      SETUP ENTRY
# =========================================================

async def setup(bot: commands.Bot):
    await bot.add_cog(TicketCog(bot))
    # Slash-Gruppe registrieren
    bot.tree.add_command(Ticket(bot))
